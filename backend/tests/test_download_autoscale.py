"""Resource pressure and recovery tests without downloads or external traffic."""
from types import SimpleNamespace
from unittest.mock import Mock
import pytest

from app.workers import download_autoscale as auto
from app.workers.launcher import commands


class Pool:
    def __init__(self, count):
        self.num_processes = count
        self.busy = False
        self.actions = []
    def grow(self, n):
        self.num_processes += n
        self.actions.append(("grow", n))
    def shrink(self, n):
        if self.busy:
            raise ValueError("all busy")
        self.num_processes -= n
        self.actions.append(("shrink", n))


@pytest.fixture
def model(monkeypatch):
    state = {"now":0, "resources":(1100,True,0.2), "demand":5}
    monkeypatch.setattr(auto.time,"monotonic",lambda:state["now"])
    monkeypatch.setattr(auto,"resource_sample",lambda:state["resources"])
    monkeypatch.setattr(auto,"save_snapshot",Mock())
    class Model(auto.DownloadAutoscaler):
        @property
        def qty(self):
            return state["demand"]
    pool=Pool(1)
    return state,pool,Model(pool,3,1)


def test_separate_pool_and_ceiling():
    d,m=commands(2,1)
    assert "--autoscale=2,1" in d
    assert "--queues=downloads" in d
    assert not any(x.startswith("--autoscale") for x in m)
    assert "--queues=music,celery" in m


def test_stable_growth_then_memory_pressure_and_recovery(model):
    state,pool,scaler=model
    assert not scaler._maybe_scale()
    state["now"]=10
    assert scaler._maybe_scale() and pool.num_processes==2
    state["now"]=15
    assert not scaler._maybe_scale()
    state["now"]=20
    assert scaler._maybe_scale() and pool.num_processes==3
    state["resources"]=(400,True,0.2)
    state["now"]=25
    pool.busy=True
    assert not scaler._maybe_scale() and pool.num_processes==3
    assert scaler.reason=="low_memory_busy"
    pool.busy=False
    state["now"]=30
    assert scaler._maybe_scale() and pool.num_processes==2
    state["now"]=35
    assert scaler._maybe_scale() and pool.num_processes==1
    state["now"]=40
    assert not scaler._maybe_scale()
    state["resources"]=(1200,True,0.2)
    state["now"]=45
    assert not scaler._maybe_scale()
    state["now"]=55
    assert scaler._maybe_scale() and pool.num_processes==2


@pytest.mark.parametrize("resources",[(800,True,0.2),(1200,False,0.2),(1200,True,1.1),(1200,True,None),(0,True,0.1)])
def test_no_growth_on_pressure(model,resources):
    state,pool,scaler=model
    state["resources"]=resources
    for now in range(0,80,10):
        state["now"]=now
        assert not scaler._maybe_scale()
    assert pool.num_processes==1


def test_snapshot_is_atomic_and_stale_is_unknown(tmp_path,monkeypatch):
    monkeypatch.setenv("DOWNLOAD_DIR",str(tmp_path))
    row={"available":True,"observed_at":auto.time.time(),"current":1,"maximum":2}
    auto.save_snapshot(row)
    assert auto.read_snapshot()==row
    row["observed_at"]-=100
    auto.save_snapshot(row)
    assert auto.read_snapshot()=={"available":False}
    assert len(list(tmp_path.iterdir()))==1
