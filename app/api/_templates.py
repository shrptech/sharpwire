"""The Jinja templates of the pages (app/templates/), for the UI and the login routes."""

from pathlib import Path

from fastapi.templating import Jinja2Templates

templates = Jinja2Templates(directory=Path(__file__).parent.parent / "templates")
