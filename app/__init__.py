"""Flask 应用工厂。

模板与静态资源放在仓库根目录（与 ``app/`` 包同级），这样本地 ``python run.py``
和容器内 ``gunicorn app.wsgi:app`` 的路径解析一致。

注意：Flask 在 :func:`create_app` 内部才导入，因此 ``import app.engine``
（纯状态机）不需要安装 Flask，单元测试可直接用标准库解释器运行。
"""

from pathlib import Path


def create_app():
    from flask import Flask

    root = Path(__file__).resolve().parent.parent
    app = Flask(
        __name__,
        template_folder=str(root / "templates"),
        static_folder=str(root / "static"),
    )
    # 让 curl / 调试时直接看到中文，而不是 \uXXXX 转义。
    app.json.ensure_ascii = False

    # 单进程内唯一的演练引擎实例；gunicorn 固定 1 worker + 多线程，
    # 引擎内部用 RLock 保证并发请求安全。
    from .engine import DrillEngine

    app.extensions["drill_engine"] = DrillEngine()

    from .routes import bp

    app.register_blueprint(bp)
    return app
