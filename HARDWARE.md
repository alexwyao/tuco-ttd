# Hardware setup and operation

Keep the robot in sight and the physical cutoff within reach. Use the cutoff immediately if the robot behaves unexpectedly. A stop command can be delayed, and the robot has no wheel-speed feedback.

## Prepare the Pi

The [simulator](README.md#run-the-simulator) works without any of these dependencies. Real hardware requires a separately provisioned TurboPi. This repository does not install the Pi drivers.

- Configure key-based SSH and verify the Pi host key. Use a local SSH alias and set `TUCO_SSH` in the terminal launching the daemon. There is no default destination.
- The Pi needs `~/turbopi/.venv/bin/python`, Pillow or OpenCV with NumPy, and a compatible `~/turbopi/dashboard.py` exposing `Camera`, `MAIN_CAMERA`, `FRONT_CAMERA`, `MotorBoard` and `Sensors`. Check the interface in [the Pi endpoint](tuco/pi_session.py). The board must independently expire motor commands, support braking and report power and readiness.
- Verify camera orientation, wheel directions, servo limits, wiring clearance, emergency stop and watchdog behavior on your hardware before allowing travel. Keep the dashboard service inactive and `/dev/ttyAMA0` free. Never run the dashboard and daemon together.
- Use one checkout for the robot. Each checkout has its own safety journal and latch. Never switch copies to bypass a stop.

## Start stationary

Stop the simulator while idle. Add `"--real"` to the MCP arguments in your local config so they read `["-m", "tuco", "mcp", "--real"]`. Open a fresh project chat. Replace `robot-alias` below with the verified alias.

```sh
export TUCO_SSH=robot-alias
uv run tuco wake
```

In a second terminal run `uv run tuco status`. Ask Codex to call `mini.observe()`. Verify real hardware, the current main camera image, board readiness, confirmed zero and disabled motion. The optional `uv run tuco watch` preview can lag. Keep its local URL private.

## Stop and recovery

Have a second terminal ready to run `uv run tuco stop`. This interrupts the active turn and latches motion independently of the chat. Closing the chat is unreliable as a stop. A servo command already accepted may still finish.

End the trial after any failed or blocked command. Never retry it. Inspect the robot, battery, link, camera, dashboard ownership and Pi emergency stop. After resolving the cause, only the operator may deliberately run `uv run tuco release`. This requires fresh healthy telemetry and confirmed zero. It cannot clear the Pi emergency stop, enable motion or resume a turn. Restarting preserves the local latch.

To change modes, shut down while idle with Ctrl+C in the daemon terminal and wait for exit.

## Supervised motion

Only the operator starts `uv run tuco wake --drive` after stationary checks. Confirm supervision and give a goal and limits. Keep the path clear of people, pets, cords, fragile objects and drops. No obstacle detection runs during a move.

Check `uv run tuco status` and a fresh `mini.observe()` before driving. Require real hardware, main camera, a live connection, `physical_motion_enabled=true`, `active=null`, `board_ready=true`, `ready=true`, `zero_written=true`, `latched=false`, `pi_estop=false` and `drive_block=null`. Stay stopped if anything is uncertain.

### Choose the next move

Use one `mini.driveThenObserve(action, power, duration_ms)` call at a time. Power is a positive duty fraction up to 0.8. Forward moves are limited to 2000 ms, pivots and reverse to 400 ms. Begin with a short, low-power move on a clear path. Check each travel power on the current surface for at most 400 ms before extending it. Allow for the entire chassis, turn sweep, drift and braking. Verify rear clearance before reversing. Camera center marks and sonar cannot establish clearance.

For every move verify `requested=1`, `applied=1`, successful completion, confirmed braking, readiness and the new image. End on a discrepancy. If only visual stability is unconfirmed, observe again while stationary. A clear image cannot prove physical standstill. Never test clearance by contact or push against resistance.

### Stationary inspection

With all motion checks satisfied and ample head and cable clearance, use `mini.inspectWithPanTiltCamera(pan, tilt)` for another angle. Angles are integer degrees from center. Positive pan turns left and positive tilt looks up. Keep within the verified mechanical limits of your assembly. The head holds its target. Get a fresh main-camera observation before driving again.

## Optional TV remote

For a paired Flipper Zero, provide `flipper_control.FlipperLink` with its Bluetooth dependencies and a trusted `~/turbopi/tv_navigation.ir` profile on the Pi. Use exact lowercase button names from [TV_BUTTONS](tuco/pi_session.py), such as `home` and `volume_up`. No device profile is bundled. Only request a press for a device you control. A motion latch does not disable the remote. Check the returned view before making another request.

## Remembering places

Camera images requested via MCP reach the client and may be retained in chat. Keep sensitive material out of view. Local state lives under `data/` for simulation and `data/real/` for hardware. The safety journal persists independently of optional notes and images.

Only with explicit permission, record useful observations in `WORLD.md` in the corresponding data directory while stopped. Distinguish observed facts from inferences. Keep people, pets, routines, private text and identifiers out of notes. Prior observations never establish clearance.

Photos require separate permission. Review the entire image first. Skip anything sensitive or uncertain. While stopped, use `mini.rememberFrame(frame, captured_at)` with the exact pair from one recent main-camera result. Link the returned relative path in the notebook. At the 64-photo limit stop saving images. Never delete photos during a session. Keep local data out of version control.
