"""Versioned conventional signed-OI estimate; not observed dealer inventory."""
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
import json
from quant_engine.gex.provider import decimal, timestamp

METHOD = 'signed-oi-gex-v1-top3-5pct'


def digest(value):
    return sha256(json.dumps(value, sort_keys=True, separators=(',', ':'), default=str).encode()).hexdigest()


def estimate(raw, symbol, scope, received):
    spot = decimal(raw['spot'], True)
    spot_at = timestamp(raw['spot_at'])
    flags = set()
    if spot_at > received or received-spot_at > timedelta(minutes=30):
        flags.add('stale_or_future_spot')
    if not raw['complete']:
        flags.add('partial_pagination')
    if not raw['session_open']:
        flags.add('outside_session')
    contracts, snapshots = raw['contracts'], raw['snapshots']
    if set(snapshots)-set(contracts):
        flags.add('unmatched_snapshot_contracts')
    strikes, inputs, excluded = defaultdict(Decimal), [], 0
    for name, row in contracts.items():
        try:
            expiry = row['expiration_date']
            day = timestamp(raw['session_date']+'T00:00:00+00:00').date()
            expiration = timestamp(expiry+'T00:00:00+00:00').date()
            if row['symbol'] != name or row['underlying_symbol'] != symbol or row['type'] not in ('call', 'put') or not 0 <= (expiration-day).days <= (0 if scope == '0dte' else 30):
                raise ValueError('Contract mismatch')
            snap = snapshots[name]
            gamma = decimal(snap['greeks']['gamma'])
            oi = decimal(row['open_interest'])
            size = decimal(row['size'], True)
            strike = decimal(row['strike_price'], True)
            if oi != oi.to_integral() or size != 100 or row.get('root_symbol', symbol) != symbol:
                raise ValueError('Unsupported adjusted contract or fractional OI')
            oi_day = row['open_interest_date']
            if oi_day != raw['prior_session']:
                flags.add('stale_or_unverified_open_interest')
            quote_at = timestamp(snap['latestQuote']['t'])
            if quote_at > received or received-quote_at > timedelta(minutes=30):
                flags.add('stale_or_future_quotes')
            exposure = gamma*oi*size*spot*spot*Decimal('.01')*(1 if row['type']=='call' else -1)
            strikes[strike] += exposure
            inputs.append(dict(symbol=name, expiration=expiry, type=row['type'], strike=str(strike), gamma=str(gamma), open_interest=str(oi), multiplier=str(size), open_interest_date=oi_day, quote_at=quote_at.isoformat()))
        except (ValueError, KeyError, TypeError):
            excluded += 1
    if excluded:
        flags.add('missing_or_invalid_contract_inputs')
    if not contracts and snapshots:
        flags.add('missing_contracts')
    nodes = [dict(strike=str(k), exposure=str(v)) for k,v in sorted(strikes.items())]
    near = [n for n in nodes if abs(Decimal(n['strike'])/spot-1)<=Decimal('.05')]
    selected = []
    for sign in (1, -1):
        selected += sorted((n for n in near if Decimal(n['exposure'])*sign>0), key=lambda n: (-abs(Decimal(n['exposure'])), Decimal(n['strike'])))[:3]
    status = 'incomplete' if flags else ('available' if inputs else 'no_contracts')
    return dict(symbol=symbol, scope=scope, methodology=METHOD, feed='indicative', data_kind='delayed', available_at=received.isoformat(), spot=str(spot), spot_at=spot_at.isoformat(), status=status, flags=sorted(flags), caveats=['Conventional calls-positive/puts-negative estimate, not dealer positions', 'Greek calculation time unavailable; quote time is not Greek freshness', 'Indicative quotes are modified; trades may be delayed', 'IEX underlying price is venue-limited', 'Gamma flip unavailable: no repricing model'], coverage=dict(contracts=len(contracts), included=len(inputs), excluded=excluded, complete=raw['complete']), nodes=nodes, selected_nodes=selected, inputs=inputs, input_hash=digest(raw))


def usable(snapshot, decision):
    age = decision-timestamp(snapshot['available_at'])
    return snapshot['status']=='available' and timedelta(0)<=age<=timedelta(minutes=15)


def room(snapshot, entry, stop, target):
    entry, stop, target = map(Decimal, (str(entry), str(stop), str(target)))
    risk = abs(entry-stop)
    if risk == 0 or target == entry:
        raise ValueError('Original stop and target required')
    direction = 1 if target>entry else -1
    nodes = [n for n in snapshot['selected_nodes'] if (Decimal(n['strike'])-entry)*direction>0]
    node = min(nodes, key=lambda n: abs(Decimal(n['strike'])-entry)) if nodes else None
    if not node:
        return dict(node=None, flagged=False)
    distance = abs(Decimal(node['strike'])-entry)
    return dict(node=node, distance=str(distance), distance_r=str(distance/risk), flagged=distance<abs(target-entry))
