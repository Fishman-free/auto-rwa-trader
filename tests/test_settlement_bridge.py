from decimal import Decimal
from pathlib import Path
import runpy
import pytest


def test_fixed_notional_bridge():
    script = Path(__file__).parents[1] / 'scripts/settlement_bridge.py'
    assert script.exists(), '需要独立的已结算费率对照'
    bridge = runpy.run_path(str(script))['bridge']
    a = [{'symbol':'A','fundingRateTimestamp':str(t),'fundingRate':'-0.001'} for t in (0, 3600000, 7200000)]
    b = [{'symbol':'B','fundingTime':'7200000','fundingRate':'0.0005'}]
    rows = bridge(a,b,'A','B',0,7200000,3600000,7200000,Decimal(10000))
    assert [x['net_usd'] for x in rows] == [10,15]
    for wrong in (a[:-1], a+a, a[:1], a+[dict(a[1],symbol='C')], [a[0],dict(a[1],fundingRate='NaN'),a[2]]):
        with pytest.raises(ValueError):
            bridge(wrong,b,'A','B',0,7200000,3600000,7200000,Decimal(10000))


def test_bridge_rejects_fractional_millis_and_bad_decimal():
    bridge = runpy.run_path(str(Path(__file__).parents[1] / 'scripts/settlement_bridge.py'))['bridge']
    row = dict(symbol='A', fundingRate='0.1', fundingRateTimestamp='3600000')
    for bad in (dict(row, fundingRateTimestamp=3600000.5), dict(row, fundingRate='bad'),
                dict(row, fundingRate='0.1_2')):
        with pytest.raises(ValueError):
            bridge([bad], [], 'A', 'B', 0, 3600000, 3600000, 7200000, Decimal(100))
    assert bridge([], [], 'A', 'B', 5, 10, 3600000, 7200000, Decimal(100)) == []
