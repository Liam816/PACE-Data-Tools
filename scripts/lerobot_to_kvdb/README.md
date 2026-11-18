# LeRobot to KVDB conversion

Run `scripts/run_lerobot_to_kvdb.sh DATASET_DIR --urdf FILENAME.urdf` or
`convert.py --input-dir ... --output-dir ... --urdf FILENAME.urdf`.
The shell also accepts `INPUT_DIR`, `OUTPUT_DIR` and `URDF=FILENAME.urdf`.
Choose a filename from `urdf/` next to `convert.py` for every conversion,
including `--labels-only`.

The robot profile resolves joint and gripper features by metadata names.
`left_claw` and `right_claw` contain the action gripper targets.
`joint_state` retains the measured state.

ATOM datasets may also use 26 features: fourteen arm joints and twelve O6 raw
hand channels. Both state and action retain every original value and ordering;
only the named arm joints enter FK. For KVDB's two legacy scalar claw fields,
`left_claw` and `right_claw` contain the corresponding hand's `thumb_flex.raw`
action target, not a reduction of the whole hand. Conversion metadata records
these feature names and the complete layouts. Source action checks cover all
twelve hand channels, excluding individually held channels as described below.

## Automatic camera mapping

PiperX profiles, including auto-detected `bi_piper_native`, accept either complete
camera set below. Source fields use the `observation.images.` prefix.

| KVDB camera | Original PiperX field | Piper native field |
| --- | --- | --- |
| `top` | `head_cam` | `head` |
| `left_wrist` | `left_cam` | `left_wrist` |
| `right_wrist` | `right_cam` | `right_wrist` |

The original `*_cam` set takes precedence when both sets are complete. Partial
sets are not combined. ATOM retains `top/left_wrist/right_wrist`; OpenArm retains
`head/left/right`. These defaults apply to both shell and Python entry points.

Three explicit `--camera-map lerobot_key=kvdb_camera` options override automatic
selection. Custom source fields must exist, and output cameras must be exactly
`top`, `left_wrist`, and `right_wrist`. If automatic matching fails, the error
lists supported sets and available video features. The resolved mapping is
recorded in `conversion_meta.json`; robot kinematics and label policies are
unchanged.

## ATOM P3 forward kinematics

For ATOM P3, pass `--urdf P3-AtomW-HRChassis-URDF-0630.urdf`. The file was copied
unchanged from `lva_ros2/configs/atom_w_p3_description/urdf/`.
Both arms use `torso_yaw_Link` as the base, with `left_wirst_yaw_Link` and
`right_wirst_yaw_Link` as the end links. Joint inputs are in radians.
`conversion_meta.json` records the selected URDF path, SHA-256 and exact FK frames.

## Source action validation

Conversion fails by default when an episode has any of these exact relations:

- All matching action features equal the state features on every frame.
- An active left or right gripper action equals its state on every frame.
- All features, or an active gripper, equal the next frame's state throughout
  the episode (the final action has no next state and is excluded).

The error identifies the episode, affected features, relation and number of
matching frames. Comparisons use feature names, including when state and action
have different column orders. Constant grippers alone are excluded because a
held gripper cannot establish action provenance. A wholly duplicated full action
vector still fails, including a constant episode. One-frame shift detection
requires at least three frames and variation in the compared state sequence.
The check detects exact copies; passing it does not certify action authenticity.

For an intentional exception, pass `--skip-action-state-check` or set
`SKIP_ACTION_STATE_CHECK=true` in either shell wrapper. Warnings remain visible,
and `conversion_meta.json` records the bypass and all detected issues under
`source_action_check`. This flag does not change the data or skip shape, finite
value, frame alignment, success or intervention validation. `--skip-verify` only
skips output verification and does not bypass source action validation.

Source validation finishes before an existing `--force` output is removed or
`--labels-only` labels are updated. `--labels-only` requires an existing KVDB and
rewrites labels and conversion metadata without encoding videos again.

An action made by copying state, including advancing state by one frame, is not
an independently recorded command. Restore original commands when available.
If commands were lost, any reconstruction must use an explicitly measured delay
and retain its simulated provenance; a generic one-frame shift is insufficient.
