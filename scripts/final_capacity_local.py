"""Disposable local ASGI+PostgreSQL+Redis mixed admission benchmark; no real media or external I/O."""
import argparse, asyncio, json, os, sys, time, socket
from collections import Counter
from pathlib import Path
from uuid import uuid4
from datetime import datetime, timezone

# Never use production endpoints or credentials.
os.environ.update(APP_ENV="test", DEBUG="false", SECRET_KEY="synthetic", JWT_SECRET_KEY="synthetic",
    POSTGRES_DB="postgres", POSTGRES_USER="agent", POSTGRES_PASSWORD="synthetic",
    DATABASE_URL="postgresql+asyncpg://agent:synthetic@127.0.0.1:55493/postgres",
    REDIS_URL="redis://127.0.0.1:56493/0", TELEGRAM_BOT_TOKEN="123456:synthetic",
    BOT_BACKEND_API_KEY="synthetic-internal-key-for-local-test-only")
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"backend"))
original_connect = socket.socket.connect
original_connect_ex = socket.socket.connect_ex
def local_only(method):
    def call(sock, address):
        if sock.family in (socket.AF_INET,socket.AF_INET6) and address[0] not in ("127.0.0.1","::1"):
            raise RuntimeError("External socket forbidden in benchmark")
        return method(sock,address)
    return call
socket.socket.connect=local_only(original_connect)
socket.socket.connect_ex=local_only(original_connect_ex)

import httpx
import redis
from fastapi import FastAPI
from sqlalchemy import text
from app.db.session import engine
from app.api.downloads import router as downloads_router
from app.api.media_tools import router as tools_router
from app.services import media_tools, download
from app.core.config import settings

# Music input is a fictional local upload; recognition/download workers are
# deliberately not started. Job completion is synthesized ONLY in the test DB.
media_tools.input_file=lambda *a,**k: Path("/not-real/synthetic-input")
download.check_instagram_access=lambda _: None
app=FastAPI()
app.include_router(downloads_router)
app.include_router(tools_router)
BASE=9000000000000

def emit(**obj):
    print(json.dumps(obj),flush=True)

async def sql(statement, **params):
    async with engine.begin() as conn:
        return (await conn.execute(text(statement), params)).all() if statement.strip().lower().startswith("select") else await conn.execute(text(statement),params)

async def seed():
    t=time.monotonic()
    assert await sql("select count(*) from users")==[(0,)]
    await sql("insert into users(telegram_id,status,is_admin) select cast(:base as bigint)+g,'ACTIVE',false from generate_series(1,200000) g",base=BASE)
    await sql("insert into media_tool_requests(id,user_id,kind,status,options,downloads,created_at,completed_at) select md5('bench-music'||g)::uuid,u.id,'music','completed','{}','{}',now(),now() from generate_series(1,25000) g join users u on telegram_id=cast(:base as bigint)+g",base=BASE)
    await sql("insert into download_jobs(user_id,source_url,status,progress,media_type,delivered_at,files_removed_at,created_at) select u.id,'https://example.invalid/old/'||g,'COMPLETED',100,'video',now(),now(),now() from generate_series(25001,50000) g join users u on telegram_id=cast(:base as bigint)+g",base=BASE)
    await sql("""insert into application_settings(key,category,value_json,is_sensitive,version)
        values ('tools.music.config','tools',cast(:cfg as json),false,1),
        ('downloads.music_queue_limit','downloads','40',false,1),
        ('downloads.queue_limit','downloads','200',false,1),
        ('downloads.recognition_interval_ms','downloads','5000',false,1)
        on conflict(key) do update set value_json=excluded.value_json""",cfg=json.dumps({"enabled":True,"provider":"shazamio","per_user_daily":2,"global_daily":-1}))
    await sql("analyze users")
    await sql("analyze media_tool_requests")
    await sql("analyze download_jobs")
    emit(stage="seed",users=200000,historical_music=25000,historical_downloads=25000,elapsed_s=round(time.monotonic()-t,2))

async def counts():
    return dict(await sql("select 'music',count(*) from media_tool_requests where status in ('pending','processing') union all select 'downloads',count(*) from download_jobs where status in ('PENDING','PROCESSING','PAUSED')"))

async def done():
    # Simulated worker ACK: no Telegram API, no media processing.
    await sql("update media_tool_requests set status='completed',completed_at=now(),files_removed_at=now() where status='pending'")
    await sql("update download_jobs set status='COMPLETED',progress=100,completed_at=now(),delivered_at=now(),files_removed_at=now() where status='PENDING'")

def latency(values):
    values=sorted(values)
    return {"p50_ms":round(1000*values[len(values)//2],2),"p95_ms":round(1000*values[int(.95*(len(values)-1))],2),"max_ms":round(1000*values[-1],2)}

async def call(client, i, kind):
    start=time.monotonic()
    if kind=="music":
        r=await client.post("/media-tools",json={"kind":"music","telegram_id":BASE+i,"request_id":str(uuid4())})
    else:
        r=await client.post("/downloads",json={"telegram_id":BASE+i,"source_url":f"https://example.invalid/synthetic/{i}","quality":"360p","media_type":"video"})
    result=r.json()
    detail=result.get("detail",{})
    code="ok" if r.status_code==200 else (detail.get("code",str(detail)) if isinstance(detail,dict) else str(detail))
    return (kind, r.status_code, code,time.monotonic()-start,result)

def report(stage, results, start, **extra):
    counts=Counter((k,str(s),c) for k,s,c,_,_ in results)
    elapsed=time.monotonic()-start
    emit(stage=stage,requests=len(results),elapsed_s=round(elapsed,2),requests_per_s=round(len(results)/elapsed,2),
         responses={"|".join(k):v for k,v in counts.items()},latency=latency([r[3] for r in results]),**extra)

async def main(mixed_count):
    with redis.Redis.from_url(settings.redis_url,decode_responses=True) as db:
        if db.dbsize():
            raise RuntimeError("Benchmark requires a dedicated empty Redis database")
    await seed()
    transport=httpx.ASGITransport(app=app,raise_app_exceptions=True)
    async with httpx.AsyncClient(transport=transport,base_url="http://local.invalid",headers={"X-Internal-Api-Key":settings.bot_backend_api_key},timeout=120) as client:
        start=time.monotonic()
        # Saturate the music queue first. Downloads must retain capacity.
        results=[]
        for kind,n,offset in (("music",100,50001),("downloads",200,50101)):
            for pos in range(0,n,25):
                results.extend(await asyncio.gather(*(call(client,offset+i,kind) for i in range(pos,min(pos+25,n)))))
        active=await counts()
        report("burst_no_drain",results,start,active=active)
        assert active=={"music":40,"downloads":160},active
        assert all(r[1] in (200,503) for r in results),Counter((r[1],r[2]) for r in results)
        # 40 music and 160 download admissions, queue rejections expected.
        assert sum(r[1]==200 for r in results)==200
        await done()
        assert await counts()=={"music":0,"downloads":0}

        start=time.monotonic(); results=[]
        for pos in range(0,mixed_count,25):
            batch=await asyncio.gather(*(call(client,51000+i,"music" if i%2==0 else "downloads") for i in range(pos,min(pos+25,mixed_count))))
            results.extend(batch)
            await done()
        report("mixed_simulated_completion",results,start,active=await counts())
        assert all(r[1]==200 for r in results),Counter((r[1],r[2]) for r in results)

        # Exercise the new outage protection at the actual API boundary.
        # Redis state is changed only in this dedicated disposable instance.
        from app.services.recognition_access import record_outage, outage_key
        record_outage("shazamio", "server", {"Retry-After": "120"})
        outage_start=time.monotonic()
        blocked=[]
        for pos in range(0,120,20):
            blocked.extend(await asyncio.gather(*(call(client,60000+i,"music" if i%2==0 else "downloads")
                                                  for i in range(pos,pos+20))))
            await done()
        report("provider_outage_mixed",blocked,outage_start,active=await counts())
        assert all(r[1]==503 and r[2]=="provider_temporarily_unavailable" for r in blocked if r[0]=="music")
        assert all(r[1]==200 for r in blocked if r[0]=="downloads")
        with redis.Redis.from_url(settings.redis_url,decode_responses=True) as db:
            db.delete(outage_key("shazamio"))   # only in the isolated benchmark
        recovered=await call(client,60121,"music")
        assert recovered[1]==200,recovered[:3]
        await done()
        emit(stage="provider_recovery",status=recovered[1],external_calls=0)

        # Real delivery-claim and receipt bookkeeping, synthetic file IDs.
        successful=[r[4]["id"] for r in results if r[0]=="downloads"][:100]
        await sql("update download_jobs set delivered_at=null, files_removed_at=null, file_size=1024 where id=any(cast(:ids as integer[]))",ids=successful)
        t=time.monotonic(); timings=[]
        for job in successful:
            start_one=time.monotonic()
            claims=await asyncio.gather(*(client.post(f"/downloads/{job}/claim-delivery") for _ in range(2)))
            assert sum(r.json()["claimed"] for r in claims)==1
            r=await client.post(f"/downloads/{job}/delivered",json={"file_id":f"synthetic-{job}","file_kind":"document","filename":"synthetic.mp4"})
            assert r.status_code==200
            timings.append(time.monotonic()-start_one)
        emit(stage="synthetic_delivery_ack",jobs=len(successful),claim_requests=2*len(successful),receipt_requests=len(successful),
             elapsed_s=round(time.monotonic()-t,2),latency=latency(timings),duplicate_claims=0)
        with redis.Redis.from_url(settings.redis_url,decode_responses=True) as db:
            queues={q:sum(db.llen(k) for k in db.scan_iter(q+"*") if db.type(k)=="list") for q in ["music","downloads","celery"]}
            emit(stage="real_redis_broker",queues=queues,memory_bytes=db.info("memory")["used_memory"],external_calls=0)
            assert queues["music"]==40+mixed_count//2+1,queues
            assert queues["downloads"]==160+mixed_count//2+60,queues
            assert queues["celery"]==0,queues
    await engine.dispose()

if __name__=="__main__":
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--disposable-local",action="store_true",help="Required: uses empty scratch DB on port 55493 and Redis on 56493; seeds 200,000 synthetic users")
    parser.add_argument("--mixed-count",type=int,default=2000)
    args=parser.parse_args()
    if not args.disposable_local or not 100 <= args.mixed_count <= 5000 or args.mixed_count%2:
        parser.error("Use --disposable-local and an even mixed count from 100 to 5000")
    asyncio.run(main(args.mixed_count))
