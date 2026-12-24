# Apple TV integration for Remote Two/3 Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## Unreleased
### Added
- Browse, search and play Apple Music without an additional app on the Apple TV. A token is only required for the library of the user.
  See [Apple Music](README.md#apple-music) for the configuration.

### Fixed
- Ignore configuration entries without identifier instead of failing at startup and overwriting the configuration file.

---

## v0.26.2 - 2026-12-07
### Changed
- Update ucapi to 0.8.0.
- Update r2-pyinstaller to 0.8.1.
- Bump ruff from 0.15.21 to 0.17.6 ([#221](https://github.com/unfoldedcircle/integration-appletv/pull/221)).
- Bump pytest-asyncio from 1.4.1 to 1.5.0 ([#218](https://github.com/unfoldedcircle/integration-appletv/pull/218)).
- Bump softprops/action-gh-release from 3.0.3 to 3.0.4 ([#215](https://github.com/unfoldedcircle/integration-appletv/pull/215)).
- Set pytest fixture loop scope.
- Ignore pyee >= 14 in dependabot as it dropped support for Python 3.11.

## v0.26.1 - 2026-11-14
### Fixed
- Apple TV 4K (4th generation) discovery with the existing pyatv dependency and future model recognition by @pgiralt ([#210](https://github.com/unfoldedcircle/integration-appletv/pull/210)).

## v0.26.0 - 2026-11-11
### Changed
- Improve startup speed by @henrikwidlund ([#199](https://github.com/unfoldedcircle/integration-appletv/pull/199)).
- Update dependencies and GitHub Actions.

## v0.25.1 - 2026-10-19
### Changed
- Update pyinstaller, websockets and zeroconf packages ([#194](https://github.com/unfoldedcircle/integration-appletv/pull/194)).

## v0.25.0 - 2026-10-19
### Fixed
- Retry app discovery when Companion is unavailable by @albaintor ([#183](https://github.com/unfoldedcircle/integration-appletv/pull/183)).
- Reconnect when Apple TV buttons stop responding by @henrikwidlund ([#189](https://github.com/unfoldedcircle/integration-appletv/issues/189)).

## v0.24.1 - 2026-08-07
### Added
- Cross-VLAN support by @henrikwidlund ([#173](https://github.com/unfoldedcircle/integration-appletv/pull/173)).

### Changed
- Use arm64 native runner and updated GitHub actions ([#166](https://github.com/unfoldedcircle/integration-appletv/pull/166)).

## v0.24.0 - 2026-07-28
### Added
- Added localization languages: da_DK, hu_HU, it_IT, no_NO, pl_PL, pt_PT

### Fixed
- Pairing patch for tvOS 27 ([#165](https://github.com/unfoldedcircle/integration-appletv/pull/165))).
- Verify scan match in `_find_atv` and bound `pyatv.connect` with a timeout ([#157](https://github.com/unfoldedcircle/integration-appletv/pull/157)).
- Back off periodic app-list/output-device scans in poll worker ([#156](https://github.com/unfoldedcircle/integration-appletv/pull/156)).
- Make debounce decorator per-instance to avoid cross-device cancellation ([#155](https://github.com/unfoldedcircle/integration-appletv/pull/155)).
- Persist full device config on reconfigure and update live instance ([#154](https://github.com/unfoldedcircle/integration-appletv/pull/154)).
- Make `connect()` idempotent and stop auth-failure self-cancel ([#153](https://github.com/unfoldedcircle/integration-appletv/pull/153)).

### Changed
- Switched translation management from Crowdin to SimpleLocalize.
- Bump ruff from 0.15.17 to 0.15.20 ([#150](https://github.com/unfoldedcircle/integration-appletv/pull/150)).
- Bump pyright from 1.1.410 to 1.1.411 ([#149](https://github.com/unfoldedcircle/integration-appletv/pull/149)).
- Bump actions/setup-python from 6.2.0 to 6.3.0 ([#147](https://github.com/unfoldedcircle/integration-appletv/pull/147)).
- Bump softprops/action-gh-release from 3.0.0 to 3.0.1 ([#144](https://github.com/unfoldedcircle/integration-appletv/pull/144)).

## v0.23.0 - 2026-07-01
### Changed
- Update pyatv to 0.18.0, removing no longer required monkey patches ([#143](https://github.com/unfoldedcircle/integration-appletv/pull/143)).
- Update dependencies.
- Update PyInstaller Docker image to 3.11.13-0.7.0

## v0.22.2 - 2026-06-05
### Fixed
- Handle pyatv deadlock exceptions ([#135](https://github.com/unfoldedcircle/integration-appletv/pull/135)).
- Ensure unique pyatv client identifiers to prevent disconnections. Fixes a regression introduced in 0.22.0 with the new power state handling ([#134](https://github.com/unfoldedcircle/integration-appletv/pull/134)).

### Changed
- Switch to new linters by @henrikwidlund ([#131](https://github.com/unfoldedcircle/integration-appletv/pull/131)).
- Pinned dependencies and cooldown for dependabot by @henrikwidlund ([#129](https://github.com/unfoldedcircle/integration-appletv/pull/129)).

## v0.22.1 - 2026-05-25
### Fixed
- Connect Apple TV after setup ([#133](https://github.com/unfoldedcircle/integration-appletv/pull/133)).
- Regression with credential type fixes in the last release, preventing setting up a new device ([#132](https://github.com/unfoldedcircle/integration-appletv/pull/132)).

## v0.22.0 - 2026-05-22
### Fixed
- Power state handling with newer tvOS by @albaintor ([#127](https://github.com/unfoldedcircle/integration-appletv/pull/127)).
- Update select- and sensor-entities if the audio output changes ([#128](https://github.com/unfoldedcircle/integration-appletv/pull/128)).

### Changed
- Reduce number of output device combinations by @henrikwidlund ([#126](https://github.com/unfoldedcircle/integration-appletv/pull/126)).
- Simplify select- and sensor-entity updates by using media-player attribute changes ([#128](https://github.com/unfoldedcircle/integration-appletv/pull/128)).
- Various linter and type fixes ([#130](https://github.com/unfoldedcircle/integration-appletv/pull/130)).

## v0.21.1 - 2026-05-11
### Fixed
- Show the correct global volume setting in the setup flow ([#125](https://github.com/unfoldedcircle/integration-appletv/pull/125)).

## v0.21.0 - 2026-05-11
### Fixed
- Regression with tvOS 26.5 by @albaintor ([#110](https://github.com/unfoldedcircle/integration-appletv/pull/110)).
- Create a valid driver.json file in the custom driver archive with custom driver_id and name ([#116](https://github.com/unfoldedcircle/integration-appletv/pull/116)).
- Entity state is not updated if Apple TV device disconnects ([#93](https://github.com/unfoldedcircle/integration-appletv/issues/93)).
- Always return the command result to the caller ([#121](https://github.com/unfoldedcircle/integration-appletv/pull/121)).

### Added
- Add remote-entity by @henrikwidlund ([#61](https://github.com/unfoldedcircle/integration-appletv/pull/61), [#115](https://github.com/unfoldedcircle/integration-appletv/pull/115)).
- Select- and sensor-entities for app and sound output by @albaintor ([#111](https://github.com/unfoldedcircle/integration-appletv/pull/111)).

### Changed
- Refactored project structure for additional entity types by @albaintor ([#107](https://github.com/unfoldedcircle/integration-appletv/pull/107)).
- Update pylint version ([#112](https://github.com/unfoldedcircle/integration-appletv/pull/112)).
- State handling refactor for improved reliability and fallback if power state API is not available ([#120](https://github.com/unfoldedcircle/integration-appletv/pull/120)).
- Refactored entity attribute update and change filter ([#122](https://github.com/unfoldedcircle/integration-appletv/pull/122)).
- Automatically wake the Apple TV from standby when a select command is received ([#123](https://github.com/unfoldedcircle/integration-appletv/pull/123)).
- Update ucapi to 0.7.0 ([#124](https://github.com/unfoldedcircle/integration-appletv/pull/124)).

## v0.20.4 - 2026-02-27
### Changed
- Update PyInstaller build image: PyInstaller 6.20.0 and updated dependencies.
- Update GitHub actions.

## v0.20.3 - 2026-02-21
### Changed
- Sort the available apps by name by @henrikwidlund ([#101](https://github.com/unfoldedcircle/integration-appletv/pull/101)).
- Removed patched functions for disconnection and global volume by @albaintor ([#97](https://github.com/unfoldedcircle/integration-appletv/pull/97)).
- Update Docker build image ([#102](https://github.com/unfoldedcircle/integration-appletv/pull/102)).
- Update ucapi to 0.5.2 ([#98](https://github.com/unfoldedcircle/integration-appletv/pull/98)).
- Update pyatv to 0.17.0 ([#95](https://github.com/unfoldedcircle/integration-appletv/pull/95)).
- Update pyee to 13.0.1  ([#100](https://github.com/unfoldedcircle/integration-appletv/pull/100)).

## v0.20.2 - 2026-01-15
### Changed
- Adapt journald log levels until the Remote supports native debug levels ([#94](https://github.com/unfoldedcircle/integration-appletv/pull/94)).

## v0.20.1 - 2025-12-24
### Changed
- Use journald log levels if running as a systemd service ([#89](https://github.com/unfoldedcircle/integration-appletv/pull/89)).

## v0.20.0 - 2025-12-23
### Changed
- Added connection retry when network is not ready. Contributed by @albaintor, thanks! ([#80](https://github.com/unfoldedcircle/integration-appletv/pull/80)).
- Update ucapi to 0.5.1 ([#88](https://github.com/unfoldedcircle/integration-appletv/pull/88)).

## v0.19.3 - 2025-11-27
### Fixed
- Artwork not being updated ([#79](https://github.com/unfoldedcircle/integration-appletv/pull/79)).
### Changed
- If a client disconnects, the connections to the ATV devices are no longer closed ([#78](https://github.com/unfoldedcircle/integration-appletv/pull/78)).

## v0.19.2 - 2025-11-21
### Fixed
- Missing state information and state info not clearing in some cases. Contributed by @henrikwidlund, thanks! ([#66](https://github.com/unfoldedcircle/integration-appletv/pull/66)).

### Changed
- Cleanup of characters that can't be rendered ([#75](https://github.com/unfoldedcircle/integration-appletv/pull/75)).
- Update ucapi library to 0.3.2 ([#68](https://github.com/unfoldedcircle/integration-appletv/pull/68)).
- Pylint fixes to satisfy repository lint rules.
- CI: bump GitHub Actions versions
  - actions/setup-node from 5 to 6 ([#70](https://github.com/unfoldedcircle/integration-appletv/pull/70)).
  - actions/download-artifact from 5 to 6 ([#73](https://github.com/unfoldedcircle/integration-appletv/pull/73)).
  - actions/upload-artifact from 4 to 5 ([#74](https://github.com/unfoldedcircle/integration-appletv/pull/74)).
  - actions/checkout from 5 to 6 ([#77](https://github.com/unfoldedcircle/integration-appletv/pull/77)).

## v0.19.1 - 2025-09-17
### Fixed
- Clear playback info when not playing. Contributed by @henrikwidlund, thanks! ([#8](https://github.com/unfoldedcircle/integration-appletv/issues/8)).
### Changed
- Update embedded Python runtime to 3.11.13 and pyinstaller to 6.16.0.

## v0.19.0 - 2025-07-23
### Fixed
- Setup flow fails when using manual IP address ([#48](https://github.com/unfoldedcircle/integration-appletv/issues/48)).

### Changed
- Externalize language strings for translations with Crowdin ([#12](https://github.com/unfoldedcircle/integration-appletv/issues/12)).
  - Add Dutch, Spanish and Swedish translations.
- Update pyatv library to 0.16.1 that should fix connection issues with tvOS 18.4+ ([#53](https://github.com/unfoldedcircle/integration-appletv/pull/53)).

## v0.18.2 - 2025-07-04
### Added
- Add support for EPG/Guide. Contributed by @henrikwidlund, thanks! ([#45](https://github.com/unfoldedcircle/integration-appletv/pull/45)).

### Fixed
- Sporadic media image replacements.

## v0.18.1 - 2025-04-26
### Changed
- update ucapi to 0.3.0

## v0.18.0 - 2025-04-25
### Added
- Set media player attribute "media_position_updated_at" ([feature-and-bug-tracker#443](https://github.com/unfoldedcircle/feature-and-bug-tracker/issues/443)).
- New global volume management and setting specific volume levels.
  - This only works for connected devices like HomePod, but not for HDMI output.
  - This feature can be disabled in the device options. Contributed by @albaintor, thanks! ([#37](https://github.com/unfoldedcircle/integration-appletv/pull/37)).

### Changed
- Update the embedded Python runtime to 3.11.12 and upgrade common Python libraries like zeroconf and websockets.

## v0.17.0 - 2025-04-06
### Added
- Configuration workflow to update MAC address or IP address if device identifiers have changed. Contributed by @albaintor, thanks! ([#30](https://github.com/unfoldedcircle/integration-appletv/pull/30)).
- New commands: mute toggle, stop. New simple commands: PLAY, PAUSE ([#35](https://github.com/unfoldedcircle/integration-appletv/pull/35)).
- PLAY_PAUSE_KEY test command for alternative play / pause handling by sending a HID key ([#36](https://github.com/unfoldedcircle/integration-appletv/pull/36), [feature-and-bug-tracker#159](https://github.com/unfoldedcircle/feature-and-bug-tracker/issues/159)).

### Fixed
- Unavailable driver after AppleTV device disconnects. Contributed by @albaintor, thanks! ([#33](https://github.com/unfoldedcircle/integration-appletv/pull/33)).

## v0.16.0 - 2025-03-24
### Fixed
- Fixes for tvOS 18.4. Contributed by @albaintor, thanks!  ([#29](https://github.com/unfoldedcircle/integration-appletv/pull/29), [#31](https://github.com/unfoldedcircle/integration-appletv/pull/31)).

## v0.15.2 - 2025-03-07
### Added
- Add handling of app deep links. Contributed by @kennymc-c, thanks! ([#27](https://github.com/unfoldedcircle/integration-appletv/pull/27)).

## v0.15.1 - 2024-12-06
### Fixed
- Multiple sound output : the current AppleTV device was disable when enabling other airplay devices ([#25](https://github.com/unfoldedcircle/integration-appletv/pull/25)).

## v0.15.0 - 2024-09-27
### Added
- Add touch gestures as simple commands, support for seeking. Contributed by @albaintor, thanks! ([#24](https://github.com/unfoldedcircle/integration-appletv/pull/24))

## v0.14.1 - 2024-07-23
### Changed
- Create a one-folder bundle with PyInstaller instead a one-file bundle to save resources.
- Change archive format to the custom integration installation archive.
- Change default `driver_id` value in `driver.json` to create a compatible custom installation archive.

## v0.14.0 - 2024-07-09
### Added
- Stream to output devices through sound mode selection. Contributed by @albaintor, thanks! ([#20](https://github.com/unfoldedcircle/integration-appletv/pull/20))

### Fixed
- Simple commands FAST_FORWARD_BEGIN and REWIND_BEGIN remained stuck in some apps. Fixed by @albaintor, thanks! ([#22](https://github.com/unfoldedcircle/integration-appletv/pull/22))

## v0.13.9 - 2024-06-14
### Added
- Simple commands for skip forward and backward, alternative FF/RW commands with companion protocol. Contributed by @albaintor, thanks! ([#19](https://github.com/unfoldedcircle/integration-appletv/pull/19))

## v0.13.8 - 2024-04-01
### Changed
- Use unique device name prefix for pairing to easily identify paired devices on Apple TV ([feature-and-bug-tracker#362](https://github.com/unfoldedcircle/feature-and-bug-tracker/issues/362)).

## v0.13.7 - 2024-03-18
### Fixed
- Prevent device power-on in standby with power-off command ([feature-and-bug-tracker#349](https://github.com/unfoldedcircle/feature-and-bug-tracker/issues/349)).

## v0.13.6 - 2024-03-13
### Changed
- Update ucapi library: filter out base64 image data in message logs.

## v0.13.5 - 2024-03-13
### Changed
- Use menu feature instead of settings for control-center ([feature-and-bug-tracker#56](https://github.com/unfoldedcircle/feature-and-bug-tracker/issues/56)).
- Enhance setup instructions that the device must be in the same network.

## v0.13.4 - 2024-03-09
### Fixed
- Invalid driver metadata file for the Remote Two ([feature-and-bug-tracker#340](https://github.com/unfoldedcircle/feature-and-bug-tracker/issues/340)).
- Temporary workaround for standby check ([#15](https://github.com/unfoldedcircle/integration-appletv/issues/15)).

## v0.13.3 - 2024-03-08
### Fixed
- Shuffle command parameter handling
### Changed
- Feature check for not always available commands, which would just time out otherwise.

## v0.13.2 - 2024-03-08
### Fixed
- Fast-forward and rewind commands.
- Automatically migrate old configuration file at startup and beginning of configuration flow, otherwise the device must be paired again.

## v0.13.1 - 2024-03-07
### Changed
- Limit discovery to Apple TV 4 and newer models. Generations 2 and 3 are not supported and would fail during pairing.
- Delayed return of initial setup-flow screen as a workaround for the web-configurator.

## v0.13.0 - 2024-03-06
### Added
- New media-player entity features ([feature-and-bug-tracker#56](https://github.com/unfoldedcircle/feature-and-bug-tracker/issues/56)):
  - context menu, control center, app switcher, top menu, rewind, fast-forward.
- Multi-device support ([#11](https://github.com/aitatoi/integration-appletv/issues/11), [feature-and-bug-tracker#118](https://github.com/unfoldedcircle/feature-and-bug-tracker/issues/118)).
- Enhanced reconfiguration and manual setup option with IP address.
- Updated German and French translations ([#6](https://github.com/aitatoi/integration-appletv/issues/6)).
### Fixed
- Only discover Apple TV devices and no longer HomePods ([feature-and-bug-tracker#173](https://github.com/unfoldedcircle/feature-and-bug-tracker/issues/173)).
- Improved disconnect & reconnect handling. This should prevent the reported BlockedStateError issues ([feature-and-bug-tracker#300](https://github.com/unfoldedcircle/feature-and-bug-tracker/issues/300)).
- Automatically wake up Apple TV if a command is sent while it is in standby.
### Changed
- Play/Pause will exit screensaver and continue playing paused media (tested with Apple TV+, YouTube).
- Updated pyatv client library to latest 0.14.5 release for common bug fixes and improvements.
- Major rewrite to support more features and to release it as open source project.
