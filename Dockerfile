# 教室 IPv4 组播离组演练台 —— Flask + 虚拟时钟状态机
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    TZ=Asia/Shanghai

WORKDIR /app

# 先装依赖，利用 Docker 层缓存
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# 拷贝应用与前端资源
COPY app/ ./app/
COPY templates/ ./templates/
COPY static/ ./static/
COPY run.py ./

EXPOSE 5000

# 容器内健康检查：只依赖 Python 标准库
HEALTHCHECK --interval=5s --timeout=4s --start-period=3s --retries=12 \
    CMD python -c "import urllib.request,sys; r=urllib.request.urlopen('http://127.0.0.1:5000/api/health', timeout=3); sys.exit(0 if r.status==200 else 1)"

# 单 worker：演练状态保存在进程内存中；多线程承载并发请求，引擎自带锁。
CMD ["gunicorn", "-w", "1", "-k", "gthread", "--threads", "8", "--bind", "0.0.0.0:5000", "--access-logfile", "-", "--error-logfile", "-", "app.wsgi:app"]
