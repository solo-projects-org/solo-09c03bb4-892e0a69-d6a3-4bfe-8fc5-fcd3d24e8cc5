"""本地开发/容器入口：python run.py 或 gunicorn 'run:app'。"""
import os

from app.web import create_app

app = create_app()

if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")))
