"""Numeric, sampled request timings; no input values or cross-request state."""
from contextlib import contextmanager
from functools import wraps
from time import perf_counter
from inspect import signature
from app.performance import current


@contextmanager
def stage(name):
    sample = current.get()
    if sample is None:
        yield
        return
    start = perf_counter()
    try:
        yield
    finally:
        key = name + '_ms'
        sample[key] = sample.get(key, 0.) + (perf_counter() - start) * 1000
        key = name + '_calls'
        sample[key] = sample.get(key, 0) + 1


def measured(name):
    def decorate(function):
        resolved = signature(function, eval_str=True)
        @wraps(function)
        def call(*args, **kwargs):
            with stage(name):
                return function(*args, **kwargs)
        call.__signature__ = resolved
        return call
    return decorate
