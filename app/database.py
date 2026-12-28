import os

from sqlalchemy import URL, create_engine


database_url = URL.create(
    drivername="postgresql+psycopg",
    username=os.getenv("POSTGRES_USER", "payments"),
    password=os.getenv("POSTGRES_PASSWORD", "local_password"),
    host=os.getenv("POSTGRES_HOST", "localhost"),
    port=int(os.getenv("POSTGRES_PORT", "5432")),
    database=os.getenv("POSTGRES_DB", "payments"),
)

engine = create_engine(database_url, pool_pre_ping=True, connect_args={"connect_timeout": 3})
