"""Daily-unit DSR and paired moving-block intervals for paper replays."""
import math
import random
from statistics import NormalDist, fmean, stdev


NORMAL = NormalDist()
GAMMA = .5772156649015329


def deflated(r, n, trials) -> dict:
    """Bailey & López de Prado; trial Sharpes are daily, kurtosis is not excess."""
    t = len(r)
    if t < 4 or n < 1 or not all(map(math.isfinite, r)) or stdev(r) < 1e-12:
        return {'dsr': None, 'sharpe': None}
    mean, sd = fmean(r), stdev(r)
    sr = mean / sd
    rms = math.sqrt(fmean((x - mean)**2 for x in r))
    z = [(x - mean) / rms for x in r]
    skew, kurt = fmean(x**3 for x in z), fmean(x**4 for x in z)
    # Do not let identical/correlated grid points collapse the selection penalty.
    sigma = max(1 / math.sqrt(t - 1), stdev(trials) if len(trials) > 1 else 0.)
    hurdle = 0.
    if n > 1:
        hurdle = -sigma * ((1 - GAMMA) * NORMAL.inv_cdf(1/n)
                           + GAMMA * NORMAL.inv_cdf(1/(math.e*n)))
    v = 1 - skew * sr + (kurt - 1) * sr**2 / 4
    dsr = NORMAL.cdf((sr - hurdle) * math.sqrt((t - 1) / v)) if v > 1e-12 else None
    return dict(dsr=dsr, sharpe=sr * math.sqrt(365), skew=skew, kurtosis=kurt,
                daily_hurdle=hurdle, trial_sd=sigma, observations=t, n=n)


def measure(r, old, n, trials) -> dict:
    if len(r) != len(old) or len(r) < 14 or not all(map(math.isfinite, r + old)):
        raise ValueError('need aligned finite daily returns')
    result = deflated(r, n, trials)
    rng = random.Random(7319)
    size = len(r)
    diff = [a - b for a, b in zip(r, old)]
    means, sharpes = [], []
    for _ in range(2000):
        idx = []
        while len(idx) < size:
            start = rng.randrange(size)
            idx.extend((start + k) % size for k in range(7))
        idx = idx[:size]
        means.append(fmean(diff[i] for i in idx))
        xs = [r[i] for i in idx]
        mu = fmean(xs)
        sd = math.sqrt(math.fsum((x - mu)**2 for x in xs) / (size - 1))
        if sd > 1e-12:
            sharpes.append(mu / sd * math.sqrt(365))

    def interval(xs):
        xs.sort()
        return [xs[int(.025 * len(xs))], xs[math.ceil(.975 * len(xs))-1]]

    result.update(delta_ci=interval(means), delta=fmean(diff),
                  sharpe_ci=interval(sharpes) if len(sharpes) >= 1900 else None)
    return result
