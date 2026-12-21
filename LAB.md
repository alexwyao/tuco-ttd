# Offline checks

Run `.venv/bin/python -m tests.bench` after [setup](README.md#run-the-simulator). It uses a temporary simulation daemon and ten calls per case over MCP stdio.

| Operation | Median round trip in one simulation run |
| --- | ---: |
| Observe | 2.3 ms |
| Simulated remote press | 360.4 ms |
| Forward for 100 ms | 117.0 ms |
| Forward for 400 ms | 422.4 ms |
| Forward for 1200 ms | 1222.0 ms |

The simulator uses real timers and a synthetic image. It cannot establish physical stopping distance, camera latency or traction. Verify those separately under supervision before relying on a new hardware setup.
