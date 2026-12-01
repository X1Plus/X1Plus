import os
import ssl
import subprocess
import asyncio
from pathlib import Path

import aiohttp
from aiohttp import web

import x1plus.utils
from .dbus import *
from jeepney import DBusAddress, new_method_call, MessageType

logger = logging.getLogger(__name__)
access_logger = logging.getLogger(__name__ + ".access")

PROTOCOL_VERSION = 0

# https uses the printers own certificate. mqtt and the camera use the same one
TLS_CERT = "/usr/etc/ssl/certs/ssl-cert-bbl.pem"
TLS_KEY = "/usr/etc/ssl/private/ssl-priv-bbl.pem"

class HTTPService():
    def __init__(self, daemon, **kwargs):
        self.daemon = daemon
        self.daemon.settings.on("http.enabled", lambda: asyncio.create_task(self.sync_startstop()))
        self.router = daemon.router
        self.runner = None
        self.startstop_lock = asyncio.Lock()
        self.app = web.Application()
        
        if x1plus.utils.is_emulating():
            static_path = Path(__file__).resolve().parent.parent.parent.parent.parent.parent / 'share' / 'www'
        else:
            static_path = "/opt/x1plus/share/www"
        logger.info(f"x1plus httpd will serve from {static_path}")
        # Show index.html when someone opens the printers ip in a browser. Without it they get a 403
        index = Path(static_path) / "index.html"
        self.app.add_routes([web.get('/', lambda request: web.FileResponse(index)), web.get('/hello', self.route_hello), web.get('/ws', self.route_websocket), web.static("/", static_path)])
    
    async def route_hello(self, request):
        return web.Response(text="Hello, world")

    async def websocket_handle_msg(self, ws, msg):
        if msg.type == aiohttp.WSMsgType.ERROR:
            logger.error(f"websocket died with exception {ws.exception()}")
            raise Exception(ws.exception())
            
        # all exceptions here will get handled by the top level exception handler
        assert msg.type == aiohttp.WSMsgType.TEXT
        pkt = msg.json()
            
        # all jsonrpc messages are RPCs here, not notifications, and so they should all have IDs
        assert pkt['jsonrpc'] == '2.0'
        assert pkt['id']
        rv = {'jsonrpc': '2.0', 'id': pkt['id']}
        if pkt['method'] == 'dbus.call':
            try:
                addr = DBusAddress(pkt['params']['object'], bus_name=pkt['params']['bus_name'], interface=pkt['params']['interface'])
                method = pkt['params']['method']
                params = pkt['params']['params']
            except Exception as e:
                rv['error'] = {'code': -32602, 'message': str(e)}
                await ws.send_json(rv)
                return
            dmsg = new_method_call(addr, method, 's', (json.dumps(params), ))
            reply = await self.router.send_and_get_reply(dmsg)
            if reply.header.message_type == MessageType.error:
                rv['error'] = {'code': 1, 'message': reply.header.fields.get(HeaderFields.error_name, 'unknown-error') }
            else:
                rv['result'] = json.loads(reply.body[0])
        else:
            rv['error'] = {'code': -32601, 'message': 'method not found'}
        await ws.send_json(rv)

    async def websocket_main(self, ws):
        "Once a websocket has authenticated, this implements the main loop."

        async def forward(q, topic):
            while True:
                payload = await q.get()
                await ws.send_json({'jsonrpc': '2.0', 'method': 'mqtt.notify', 'params': { 'topic': topic, 'payload': payload } })

        with self.daemon.mqtt.request_messages() as requestq, self.daemon.mqtt.report_messages() as reportq:
            # Cleans up the forwarders when the websocket closes. If one is left running x1plusd stops working
            try:
                async with asyncio.TaskGroup() as tg:
                    forwarders = [tg.create_task(forward(requestq, 'request')), tg.create_task(forward(reportq, 'report'))]
                    async for msg in ws:
                        await self.websocket_handle_msg(ws, msg)
                    for t in forwarders:
                        t.cancel()
            except ExceptionGroup as eg:  # Unwrap it so the log shows the real error
                raise eg.exceptions[0]
    
    async def route_websocket(self, request):
        ws = web.WebSocketResponse(autoping=True, heartbeat=10)
        await ws.prepare(request)
        
        access_logger.info("websocket is connecting")
        
        try:
            await ws.send_json({"jsonrpc": "2.0", "method": "hello", "params": { "x1plus_protocol_version": PROTOCOL_VERSION }})
            
            # the first packet should be an auth packet; we just special
            # case this, I suppose
            authpkt = await ws.receive_json()
            try:
                assert authpkt["method"] == "auth"
                assert 'id' in authpkt
                password = authpkt["params"]["password"]
            except Exception as e:
                await ws.send_json({"jsonrpc": "2.0", "error": {"code": -32601, "message": "first packet must be a valid auth packet"}})
                await ws.close()
                return ws
            
            system_password = self.daemon.settings.get('http.password', None)
            if system_password is None: # we have to do it the hard way, I guess
                with open('/config/device/access_token', 'r') as f:
                    system_password = f.read().strip()
            if system_password != "" and password != system_password:
                await ws.send_json({"jsonrpc": "2.0", "error": {"code": -1, "message": "permission denied"}, "id": authpkt['id']})
                await ws.close()
                return ws
            await ws.send_json({"jsonrpc": "2.0", "result": 0, "id": authpkt['id']})
            
            await self.websocket_main(ws)
        except Exception as e:
            logger.error(f"websocket had exception {e}")
            import traceback
            traceback.print_exception(e)
            await ws.close()

        logger.info("goodbye, websocket")
        return ws
    
    async def task(self):
        await self.sync_startstop()

    async def sync_startstop(self):
        # Stopping waits for open websockets to close. If the setting changes again meanwhile it waits here and then uses the newest one
        async with self.startstop_lock:
            await self._sync_startstop()

    async def _sync_startstop(self):
        enabled = self.daemon.settings.get("http.enabled", False)

        if self.runner and not enabled:
            await self.runner.cleanup()  # Also stops both ports
            self.runner = None

        if enabled and not self.runner:
            self.runner = web.AppRunner(self.app, access_log=access_logger, logger=logger)
            await self.runner.setup()
            bind_addr = self.daemon.settings.get("http.bind.addr", "0.0.0.0")

            # Keep plain http as a fallback if https doesnt work
            site = web.TCPSite(self.runner, bind_addr, self.daemon.settings.get("http.bind.port", 80))
            await site.start()
            logger.info(f"X1Plusd httpd is running on {site.name}")
            try:  # If https cant start plain http still works
                ssl_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
                ssl_context.load_cert_chain(TLS_CERT, TLS_KEY)
                site = web.TCPSite(self.runner, bind_addr, self.daemon.settings.get("http.bind.https_port", 443), ssl_context=ssl_context)
                await site.start()
                logger.info(f"X1Plusd httpd is running on {site.name}")
            except (OSError, ssl.SSLError) as e:
                logger.error(f"HTTPS not started ({e}); plain HTTP only")
