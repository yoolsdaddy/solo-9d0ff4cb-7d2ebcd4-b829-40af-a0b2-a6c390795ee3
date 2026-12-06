"""本地开发启动：python run.py（容器内默认使用 gunicorn，见 Dockerfile）。"""

from app import create_app

app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=5000, threaded=True)
