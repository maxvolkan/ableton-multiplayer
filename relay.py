# Tiny room relay: everyone connected to wss://host/<CODE> gets everyone else's messages.
# Deploy anywhere that runs Python and allows WebSockets (Render, Fly, Railway, a VPS). Needs: pip install websockets
import asyncio
import os

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

rooms = {}


async def handler(ws):
    path = ws.request.path
    room = rooms.setdefault(path, set())
    if len(room) >= 8:
        await ws.close(1008, 'room full')
        return
    room.add(ws)
    try:
        async for msg in ws:
            for other in list(room):
                if other is not ws:
                    try:
                        await other.send(msg)
                    except Exception:
                        pass
    except ConnectionClosed:
        pass  # someone dropped off without saying bye
    finally:
        room.discard(ws)
        if not room:
            rooms.pop(path, None)


def health(conn, request):
    if request.headers.get('Upgrade', '').lower() != 'websocket':
        return conn.respond(200, 'ok\n')  # so hosting health checks pass


async def main(host='0.0.0.0', port=None):
    port = port or int(os.environ.get('PORT', 8765))
    async with serve(handler, host, port, max_size=None, process_request=health,
                     ping_interval=None) as server:  # big transfers queue pings behind megabytes; don't drop anyone
        print('relay on port', port)
        await server.serve_forever()


if __name__ == '__main__':
    asyncio.run(main())
