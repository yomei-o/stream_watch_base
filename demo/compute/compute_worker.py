"""常駐コンテナの試し用: 円周率の桁と素数をひたすら計算して、10 秒おきに進み具合をログ（標準出力）に出す。
止めるまで動き続ける（ECS のタスクを止めると SIGTERM で終わる）。"""
import os, signal, sys, time

stop = False
def on_term(*_):
    global stop
    stop = True
signal.signal(signal.SIGTERM, on_term)

def pi_digits():  # Gibbons の spigot: 円周率の桁を 1 つずつ
    q, r, t, k, n, l = 1, 0, 1, 1, 3, 3
    while True:
        if 4 * q + r - t < n * t:
            yield n
            q, r, n = 10 * q, 10 * (r - n * t), (10 * (3 * q + r)) // t - 10 * n
        else:
            q, r, t, k, n, l = q * k, (2 * q + r) * l, t * l, k + 1, (q * (7 * k + 2) + r * l) // (t * l), l + 2

def is_prime(n):
    if n < 2: return False
    if n % 2 == 0: return n == 2
    i = 3
    while i * i <= n:
        if n % i == 0: return False
        i += 2
    return True

t0 = time.time(); last = t0
digits = pi_digits(); pi = ""; nd = 0
cand, nprimes, last_prime = 1, 0, 0
# サーバ（watch API）が PROJECT_ID と PROJECT_NAME を渡す
print("start: pi digits and primes (project %s %s)" % (os.environ.get("PROJECT_NAME", "-"), os.environ.get("PROJECT_ID", "-")),
      flush=True)
# 立て直し（restart）を試すため: CRASH_AFTER 秒たったら、わざと終了コード 1 で終わる（無ければ止めるまで動く）
crash_after = float(os.environ.get("CRASH_AFTER", "0") or 0)
while not stop:
    if crash_after and time.time() - t0 >= crash_after:
        print("crash on purpose after %.0f s (CRASH_AFTER)" % (time.time() - t0), flush=True)
        sys.exit(1)
    for _ in range(20):
        d = next(digits); nd += 1
        if len(pi) < 30: pi += str(d)
    for _ in range(200):
        cand += 1
        if is_prime(cand): nprimes += 1; last_prime = cand
    now = time.time()
    if now - last >= 10:
        print("%6.0f s  pi: %d digits (%s.%s...)  primes: %d found, largest %d" %
              (now - t0, nd, pi[0], pi[1:], nprimes, last_prime), flush=True)
        last = now
print("stopped by SIGTERM after %.0f s: %d digits of pi, %d primes" % (time.time() - t0, nd, nprimes), flush=True)
sys.exit(0)
