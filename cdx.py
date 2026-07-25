import math

price = 64793
stop_lose = 65062
max_lose = 0.02
money = 141
lev = 20

dir = 1  # long or short
if stop_lose > price:
    dir = -1

lost = money * max_lose
d = abs(price - stop_lose) / price
# inv * lev * d = lost
inv = lost / (lev * d)
b1 = price * (1 + dir * d * 0.5)
b2 = price * (1 + dir * d * 1)
b3 = price * (1 + dir * d * 1.5)
print(f"lev: {lev}, invest: {inv},pos: {inv*lev}, 0.5x: {b1}, 1x: {b2}, 1.5x: {b3}")
