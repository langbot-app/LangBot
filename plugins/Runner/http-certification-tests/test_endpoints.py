import asyncio
import importlib

import pytest
from test_isolation import load


@pytest.mark.parametrize("name", ["dify", "n8n"])
@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "https://user:secret@example.org",
        "http://example.org/#fragment",
        "http://example.org/\nheader",
    ],
)
def test_invalid_endpoint_rejected_before_io(name, url):
    with load(name):
        m = importlib.import_module("pkg." + name + "_client")
        cls = getattr(
            m,
            {
                "dify": "AsyncDifyClient",
                "n8n": "AsyncN8nClient",
            }[name],
        )
        kwargs = {"api_key": "fixture"} if name != "n8n" else {}
        kwargs["webhook_url" if name == "n8n" else "base_url"] = url
        with pytest.raises(ValueError):
            cls(**kwargs)


def test_no_redirect_file_download():
    from aiohttp import web

    async def run():
        visits = []

        async def redirect(request):
            visits.append("redirect")
            return web.Response(status=307, headers={"Location": "/sink"})

        async def sink(request):
            visits.append("sink")
            return web.json_response({"code": 0, "data": {"id": "id"}})

        app = web.Application()
        app.router.add_route("*", "/sink", sink)
        app.router.add_route("*", "/{path:.*}", redirect)
        server = web.AppRunner(app)
        await server.setup()
        site = web.TCPSite(server, "127.0.0.1", 0)
        await site.start()
        base = "http://127.0.0.1:" + str(site._server.sockets[0].getsockname()[1])
        try:
            with load("dify"):
                m = importlib.import_module("pkg.dify_client")
                client = m.AsyncDifyClient("fixture", base_url=base)
                try:
                    await client.download_file(base + "/file")
                except Exception:
                    pass
                assert visits == ["redirect"]
        finally:
            await server.cleanup()

    asyncio.run(run())
