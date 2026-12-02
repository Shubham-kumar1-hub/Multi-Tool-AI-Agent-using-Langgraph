import os, time, psycopg
from dotenv import load_dotenv
load_dotenv()

t = time.time()
c = psycopg.connect(os.getenv("DATABASE_URL"))
print("new connection:", round(time.time() - t, 2), "s")
for _ in range(3):
    t = time.time()
    c.execute("select 1")
    print("one query:", round(time.time() - t, 3), "s")