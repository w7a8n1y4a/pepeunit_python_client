# Client Framework for Pepeunit

<div align="center">
    <img align="center" src="https://pepeunit.com/images/pepeunit-og.jpg"  width="640" height="320">
</div>

A Python client for Pepeunit 1.6.0 Units using contract version V1. It connects to the REST API and MQTT broker, applies device settings, and handles standard Unit commands. [SDK contract and implementation guide](https://git.pepemoss.com/pepe/pepeunit/pepeunit/-/blob/master/docs/en/developer/libraries/AGENTS.md).

## Installation

Requires Python 3.12 or newer. The package includes the REST and MQTT clients and installs HTTPX and Paho MQTT as dependencies.

Run the installation from the root of this checkout.

```bash
python -m pip install .
```

## Usage Example

Create a Unit from the [universal test Unit](https://git.pepemoss.com/pepe/pepeunit/units/universal_test_unit) repository and copy its `.env` from **Control → Unit files** into `example/`. Run the example from a checkout with the package installed.

```bash
cd example
python basic.py
```

The example fetches `io_topics.yml` on connect, exchanges MQTT counter messages, and writes logs to `log.ndjson`. It also demonstrates Unit Storage, linked UnitIO queries, and AES-GCM.

## API Reference

### PepeunitClient

Main client class for interacting with the PepeUnit platform.

| Method | Description |
|--------|-------------|
| `get_system_state()` | Returns the installed tag and available `time`, `memory`, `network`, and `cpu` measurements |
| `set_mqtt_input_handler(handler)` | Sets a custom handler for incoming MQTT messages |
| `download_env(file_path)` | Downloads the device `.env` and applies it when saved to the client's active settings file |
| `connect()` | Fetches IO topics and connects to the MQTT broker |
| `disconnect()` | Stops the MQTT connection and message dispatcher |
| `refresh_io_topics()` | Fetches `io_topics.yml` and replaces MQTT subscriptions |
| `set_state_storage(state)` | Saves a string to Unit Storage |
| `get_state_storage()` | Returns the stored string |
| `update_device_program(archive_path, tag_name=tag_name)` | Extracts and applies update archive to the device |
| `publish_to_topics(topic_key, message, codec=None)` | Publishes to a named output with its configured QoS. Use `codec="json"` for a Python value, `"utf8"` for text, or `"raw"` for bytes. Omit `codec` to pass a pre-encoded payload |
| `run_main_cycle()` | Runs the main application cycle (blocking) |
| `set_output_handler(output_handler)` | Sets a custom handler for output operations |
| `set_custom_update_handler(custom_update_handler)` | Sets a handler called with `(client, payload)` for firmware updates |
| `set_env_update_handler(handler)` | Calls `handler(client)` after applying validated settings. Use this to apply application-specific settings |
| `set_reset_handler(handler)` | Calls `handler(client)` on `Reset` when the application manages its own restart |
| `stop_main_cycle()` | Stops the running main cycle |

The client publishes the result of `get_system_state()` on the `state` output. `time.uptime` counts milliseconds since client initialization, and `time.current_datetime` is the device clock in whole milliseconds since the Unix epoch (1970-01-01T00:00:00Z).

Memory values are in bytes. `memory.ram_free` is the operating system's estimate of available RAM. `memory.flash_free` and `memory.flash_size` describe the filesystem containing the Unit's `.env`. `cpu.frequency` is in hertz and `cpu.cores` is the logical core count.

On Linux, macOS, BSD, and Windows the client looks for an IPv4 default route first, then an IPv6 default route. When the default route is unavailable, the client can report the address and netmask of an unambiguous active interface. The report omits measurements the operating system does not expose.

The server sends commands as JSON objects with a `command` field (`Update`, `EnvUpdate`, `IOTopicsUpdate`, `LogSync`, or `Reset`). An `Update` includes the tag name in `pu_tag_version`, the download URL in `asset_url`, and the file name in `asset_name`. The client installs ZIP, TAR, or TGZ archives and downloads the Unit's `.env` separately. Custom update handlers can install other asset types.

`IOTopicsUpdate` fetches `io_topics.yml` and waits for the broker to acknowledge subscription changes before switching the topic map. The client fetches the current map again after reconnecting. When REST is temporarily unavailable, it can use the last accepted map while retrying the fetch.

`EnvUpdate` validates and applies the typed values to `client.settings`. Changes to the instance address, credentials, broker address, port, or MQTT timing replace the active MQTT session. The client retains the working configuration if the new session fails. The reported tag always describes the running program. For MQTT TLS, pass an `ssl.SSLContext` as `mqtt_tls`; the client configures MQTT TLS independently of `PU_HTTP_TYPE`. Paho advertises the shorter of `PU_MQTT_KEEPALIVE` and `PU_MQTT_PING_INTERVAL` as its keepalive to respect both timing limits.

The built-in updater stages the archive and downloads the environment for the selected tag before installing any files. If a file replacement fails, it restores the files already replaced. When an update stages a new program without restarting it, the client continues to report the running tag until the new process starts.

### Logger

The logger writes one JSON object per line to its NDJSON file and publishes JSON batches on the `log` output. `PU_MAX_LOG_LENGTH=0` disables local retention. Each log entry contains at most 4096 UTF-8 bytes of text.

| Method | Description |
|--------|-------------|
| `debug(message, file_only=False)` | Logs a debug-level message |
| `info(message, file_only=False)` | Logs an info-level message |
| `warning(message, file_only=False)` | Logs a warning-level message |
| `error(message, file_only=False)` | Logs an error-level message |
| `critical(message, file_only=False)` | Logs a critical-level message |
| `get_full_log()` | Returns all log entries as a list |
| `iter_log()` | Returns an iterator over log entries |
| `reset_log()` | Clears all log entries |

### IOTopics

`client.io_topics` provides the Unit's MQTT addresses in `domain/uuid` format and their QoS levels.

| Method | Description |
|--------|-------------|
| `input_name(topic)` | Returns the name for an input MQTT address |

**Properties**

| Property | Description |
|----------|-------------|
| `input` | Maps input names to entries with `topic` and `qos` |
| `output` | Maps output names to entries with `topic` and `qos` |

### Settings

Configuration management for PepeUnit client.

| Method | Description |
|--------|-------------|
| `load_from_file()` | Loads settings from the environment file |

**Properties**

| Property | Description |
|----------|-------------|
| `unit_uuid` | Extracts and returns unit UUID from auth token |

### FileManager

Parses the typed `.env` supplied by Pepeunit.

| Method | Description |
|--------|-------------|
| `read_env(file_path)` | Reads the device `.env` and decodes settings into their original types |
| `parse_env(content)` | Decodes the contents of a device `.env` file |

### PepeunitMqttClient

MQTT client implementation for PepeUnit.

| Method | Description |
|--------|-------------|
| `connect()` | Connects to MQTT broker and starts message loop |
| `disconnect()` | Disconnects from MQTT broker and stops message loop |
| `wait_ready(timeout)` | Waits for the connection and successful subscription acknowledgements |
| `set_input_handler(handler)` | Sets handler function for incoming MQTT messages |
| `set_subscriptions(topics)` | Applies a mapping of input MQTT addresses to QoS levels |
| `publish(topic, message, qos=0)` | Publishes a message with the specified QoS |

### PepeunitRestClient

REST API client for Pepeunit. Requests use the fixed `/api/v1` path at the instance selected by `PU_HTTP_TYPE` and `PU_DOMAIN`.

| Method | Description |
|--------|-------------|
| `download_update(file_path, asset_url=url)` | Downloads the selected release asset |
| `download_env(file_path)` | Downloads the device `.env` from `GET /units/{uuid}/env` |
| `get_env_max_size()` | Returns `max_chars` from `GET /units/{uuid}/env/max-size` |
| `get_io_topics()` | Fetches and decodes `GET /units/{uuid}/topics` |
| `get_selected_firmware()` | Returns the selected tag's UUID and name from `GET /units/{uuid}/firmware` |
| `set_state_storage(state)` | Saves a string with `PUT /units/{uuid}/storage` |
| `get_state_storage()` | Returns the stored string from `GET /units/{uuid}/storage` |
| `get_input_by_output(topic, limit=100, offset=0)` | Lists linked inputs in the `unit_ios` field of `GET /unit-io` |
| `get_units_by_ios(unit_io_uuids, limit=100, offset=0)` | Filters `GET /units` by UnitIO UUIDs |

### AesGcmCipher

Use a Base64-encoded key of 16, 24, or 32 bytes.

Method | Description
--- | ---
`aes_gcm_encode(data: str, key: str) -> str` | Encrypts text and returns `base64(nonce).base64(cipher)`.
`aes_gcm_decode(data: str, key: str) -> str` | Decrypts encoded string back to plaintext.

### Enums

| Entity | Key | Description |
|--------|-----|-------------|
| `LogLevel` | `DEBUG` | Debug level logging |
| `LogLevel` | `INFO` | Information level logging |
| `LogLevel` | `WARNING` | Warning level logging |
| `LogLevel` | `ERROR` | Error level logging |
| `LogLevel` | `CRITICAL` | Critical level logging |
| `BaseInputTopicType` | `UPDATE` | Update command topic |
| `BaseInputTopicType` | `ENV_UPDATE` | Environment update command topic |
| `BaseInputTopicType` | `IO_TOPICS_UPDATE` | `io_topics_update` command topic |
| `BaseInputTopicType` | `LOG_SYNC` | Log synchronization command topic |
| `BaseInputTopicType` | `RESET` | Restart command topic |
| `BaseOutputTopicType` | `LOG` | Log output topic |
| `BaseOutputTopicType` | `STATE` | State output topic |
| `RestartMode` | `RESTART_EXEC` | Restart using os.execv (replaces process) |
| `RestartMode` | `ENV_TOPICS_ONLY` | Reload settings and IO topics after installing the archive. Report the running tag until restart |
| `RestartMode` | `NO_RESTART` | Extract archive without restarting the process |
