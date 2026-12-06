"""gunicorn 入口：``gunicorn -w 1 -k gthread --threads 8 app.wsgi:app``。"""

from . import create_app

app = create_app()
