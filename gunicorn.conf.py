# gunicorn 配置：SQLite 不适合多 worker 并发写，单 worker + 线程 + 应用层写锁
bind = "0.0.0.0:5000"
workers = 1
threads = 4
timeout = 60
