# Perception subscriptions

Open **感知订阅** in the EX Dashboard. Enter the management credential. Select **新建**, select a source, then select its fields and consumers. Set the source lifetime in seconds. Select **保存订阅**. Select **读取最新数据** to see the selected values, current images and expired sources.

EX stores views in `profiles/default/worldstate_views.json` under its data directory. Each view has a stable ID and its own revision. A revision conflict requires a refresh before the next edit.

| Source key | Data |
| --- | --- |
| `plugin:<id>:vision` or `plugin:<id>:scan` | Output of a running provider |
| `ex:<publisher_id>:<topic>` | The publishing plugin's EX Topic payload |
| `ros:<package>/msg/<Type>:/<topic>` | A discovered ROS 2 topic with installed typesupport |
| `plugin:worldstate:camera1` or `plugin:worldstate:camera2` | A JetMax camera frame and its JPEG reference |

The dashboard shows named sources and fields. Add installation-specific labels to `profiles/default/worldstate_labels.json`. Use a source key as the property name. Each entry accepts a Chinese `name` and a `fields` object. For example, a temperature publisher can declare `{"ex:room:room.temperature":{"name":"室温","fields":{"celsius":["温度","摄氏度"]}}}`. The backend retains the original paths for model and plugin reads. The editor shows a notice for entries that still need a name.

A source can declare field paths in its manifest under `publishes[].fields`. EX also discovers paths from received payloads and ROS message types. For a JSON object in `std_msgs/msg/String`, use paths such as `json.ready`. For a list of detections, use a path such as `objects[].score`. The embedded YOLO `raw_packet` exposes its JPEG through the `image` field.

Each source row includes its key, frame, epoch, reception time, age, values and errors. A stale source returns null values and a reason. A missing field has an entry in `field_errors`. A projected array contains up to 256 entries. The field error `array_truncated` identifies the prefix of a longer array.

## Plugin reads

Select the receiving plugin in the Dashboard. Use the plugin context to subscribe to `worldstate.views.<view_id>`. EX publishes updates when data, freshness or the view revision changes.

For one read, open the reply inbox before publishing the request. Use a unique `request_id` to correlate the reply. The optional `fields` map selects a subset of the view.

```python
reply = context.subscribe("worldstate.reply.reader", max_messages=8)
context.topic_bus.publish_payload(
    "reader.worldstate.read",
    source="reader",
    timestamp=time.time(),
    payload={"request_id": request_id, "view_id": view_id},
)
```

Here, `reader` is the registered plugin ID. The reply contains `request_id` and `result`. Close the inbox when the plugin unloads.

## Model reads

Select **EX 决策模型** to include a view in OpenAI JSON action binding, Jev or Laya input. OpenAI JSON can request up to two exact JPEG references within its request deadline.

Select **上层 AstrBot** to make the view available through `upper.worldstate.read`. A.E.B. supplies `read_astrbotex_worldstate` to the originating session. Its operations are `list`, `read` and `image`. The `image` operation takes the view ID and the exact reference from a previous read.

A JPEG reference contains the source key, epoch, frame and SHA-256. EX retains up to 32 offered image references in memory until their source TTL expires. Source restarts and view edits invalidate earlier offers. A new read supplies a fresh reference.

## JetMax compatibility

EX discovers an existing `worldstate` installation and uses its configuration, bindings and activation state. In a new data directory, EX registers the packaged JetMax adapter. Enable this adapter to use the JetMax sources. The adapter publishes `worldstate.snapshot` and `worldstate.health`. Generic subscriptions can also run independently of this adapter.
