from concurrent.futures import Future

def completed(value):
    future = Future()
    future.set_result(value)
    return future
