import runpy, time
m = runpy.run_path('dockdeck.py', run_name='dd')
assert m['hsize'](999) == '999 o' and m['hsize'](1_500_000) == '1,5 Mo' and m['hsize'](2.5e12) == '2,50 To'
assert m['ago'](time.time() - 7200) == 'il y a 2 h' and m['ago'](time.time() - 2 * 31536000) == 'il y a 2 ans'
assert m['cstate']({'State': 'running', 'Status': 'Up 2h (unhealthy)'}) == 'unhealthy'
assert m['cstate']({'State': 'exited', 'Status': 'Exited (0)'}) == 'exited'
assert m['iso']('0001-01-01T00:00:00Z') is None and m['iso']('2026-01-01T00:00:00.123456789Z') == 1767225600
print('ok')
s = {'cpu_stats': {'cpu_usage': {'total_usage': 300}, 'system_cpu_usage': 2000, 'online_cpus': 4},
     'precpu_stats': {'cpu_usage': {'total_usage': 100}, 'system_cpu_usage': 1000},
     'memory_stats': {'usage': 500, 'limit': 1000, 'stats': {'inactive_file': 100}},
     'networks': {'eth0': {'rx_bytes': 1000, 'tx_bytes': 10}}}
d = m['parse_stats'](s)
assert d['cpu'] == 80 and d['mem'] == 400 and not d['rated']
assert m['parse_stats']({'cpu_stats': {}}) is None
d2 = m['parse_stats']({**s, 'networks': {'eth0': {'rx_bytes': 3000, 'tx_bytes': 10}}}, {**d, 't': d['t'] - 2})
assert d2['rated'] and 900 < d2['rrx'] <= 1000
print('stats ok')
