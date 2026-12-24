"""Real fleet server that logs every build_overview call per request path."""
import sys, uvicorn
from fleet import ui_nav, ui_overview, ui_routes
from fleet.app import app

build = ui_overview.build_overview
def counting(*args):
    print("BUILD", flush=True)
    return build(*args)
ui_routes.build_overview = ui_nav.build_overview = counting

@app.middleware("http")
async def log_path(request, call_next):
    print("REQUEST", request.url.path, flush=True)
    return await call_next(request)

uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
