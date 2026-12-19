# Perception subscriptions

Sign in to the EX Dashboard and open **感知订阅**. The page uses the existing Dashboard session. Select **新建**, select a source, then select its fields and consumers. Set the source lifetime in seconds. Select **保存订阅**. Select **读取最新数据** to see the selected values, current images and expired sources.

EX stores views in `profiles/default/worldstate_views.json` under its data directory. Each view has a stable ID and its own revision. A revision conflict requires a refresh before the next edit.

| Source key | Data |
| --- | --- |
| `plugin:<id>:vision` or `plugin:<id>:scan` | Output of a running provider |
| `ex:<publisher_id>:<topic>` | The publishing plugin's EX Topic payload |
| `ros:<package>/msg/<Type>:/<topic>` | A discovered ROS 2 topic with installed typesupport |
| `plugin:<id>:<output>` | A named output declared in the installed plugin manifest |

The dashboard shows named sources and fields. Add installation-specific labels to `profiles/default/worldstate_labels.json`. Use a source key as the property name. Each entry accepts a Chinese `name` and a `fields` object. For example, a temperature publisher can declare `{"ex:room:room.temperature":{"name":"室温","fields":{"celsius":["温度","摄氏度"]}}}`. The backend retains the original paths for model and plugin reads. Unlabelled entries stay selectable under their technical names.

A source can declare field paths in its manifest under `publishes[].fields`. EX also discovers paths from received payloads and ROS message types. For a JSON object in `std_msgs/msg/String`, use paths such as `json.ready`. For a list of detections, use a path such as `objects[].score`. The embedded YOLO `raw_packet` exposes its JPEG through the `image` field.

Each source row includes its key, frame, epoch, reception time, age, values and errors. A stale source returns null values and a reason. A missing field has an entry in `field_errors`. A projected array contains up to 256 entries. The field error `array_truncated` identifies the prefix of a longer array.

## ROS subscription lifecycle

The environment manager mirrors the latest accepted message from a matching plugin subscription without consuming its queue. When no matching port exists, it opens a temporary subscription for the selected source. It switches back when a plugin subscribes and releases the reader after the last view drops the source. A new binding cannot reuse samples from the previous binding.

## Plugin reads

Select the receiving plugin in the Dashboard. Use the plugin context to subscribe to `worldstate.views.<view_id>`. EX publishes the latest view every 100 ms. A slow subscriber can miss intermediate views. Use the ledger for action events.

Check `heartbeat_age_ms` to monitor the publisher. A direct read does not advance this clock. Each source has a separate `age_ms` and `age_basis`. A receipt time gives a lower bound on data age. A publication time excludes delays before publication. A local camera read can include buffered input. Only use a timestamp from a known clock domain to estimate exposure time.

For compound snapshots, check `field_age_ms` and `field_errors`. A fresh joint update can accompany an expired camera value. EX returns null for the expired field.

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

Select **原会话助手** to make the view available through `upper.worldstate.read`. A.E.B. supplies `read_astrbotex_worldstate` to the originating session. Its operations are `list`, `read` and `image`. The `image` operation takes the view ID and the exact reference from a previous read.

A JPEG reference contains the source key, epoch, frame and SHA-256. EX retains up to 32 offered image references in memory until their source TTL expires. Source restarts and view edits invalidate earlier offers. A new read supplies a fresh reference.

## Plugin-defined outputs

An optional plugin can advertise additional data sources in its own `plugin.json`. The plugin manager discovers them without installing any device-specific code in EX. An example for a plugin whose ID is `lab` follows.

```json
{
  "worldstate": {
    "outputs": {
      "front": {"label": "前置相机", "fields": ["image", "frame_id"]}
    },
    "labels": {
      "plugin:lab:front": {"fields": {"frame_id": ["帧号", ""]}}
    }
  }
}
```

For `plugin:lab:front`, EX calls the running plugin's `read_view_source("front")` through its actor. Return a dictionary with `data` (field values), `received_ns` (the original local monotonic reception time in nanoseconds), `source_epoch` (an identifier that changes on restart), `frame` (the frame identifier) and optionally `image` (JPEG bytes, maximum 2 MiB). Keep reception times stable across reads of the same sample. The built-in outputs `vision` and `scan` are reserved. Source keys remain valid in saved views even when a plugin is offline.

For EX topics, include `source_epoch` in the payload if frame numbers can restart. EX orders incoming messages by bus commit order and keeps reception time separate from sample time. Distinct frames can be delivered even when their reception times match. Installation labels override plugin labels. If a source or field lacks a friendly label, the editor falls back to its technical key.

## Shared clock and input handling

EX runs one WorldState service. Every 100 ms it updates `context.topic_bus.worldstate_heartbeat_ns`, even when no views exist. A plugin can publish health when the value changes. Ignore `None` and skip missed ticks. Keep the sample timestamp independent of this clock.

For independent subscription handles, use `SubscriptionInputs` from `astrbot_ex.worldstate.inputs`. Call `add(port, handle)` once per port. From the plugin actor, call `poll()` and process each completed future separately. Its result is a pair of subscription status and the latest item, which can be `None`. One blocked handle cannot queue more reads. New reads share a 5 ms wait budget. Call `reset()` on a runtime or binding change to discard late results. Call `close()` on unload.

Use `worldstate.freshness` in the plugin manifest to declare how to check each source. For example, a sensor can report the time it held a measurement before publication.

```json
{
  "worldstate": {
    "freshness": {
      "ros:lab_msgs/msg/Reading:/lab/sensor": {
        "max_age_ms": 200,
        "valid_field": "valid",
        "age_field": "elapsed_ms",
        "epoch_field": "boot_id"
      }
    }
  }
}
```

Use the exact source key. The age limit can only shorten the view lifetime. EX adds the reported nonnegative age to the elapsed time. The validity field must be true. A change in the ROS epoch permits frame numbers to restart. Missing required fields and conflicting rules from active plugins invalidate the sample. An EX publisher can declare rules only for its own topics. For EX topics, use `source_epoch` in the payload instead of `epoch_field`.

## JetMax installation

EX can run without any JetMax code. For JetMax, update EX first. In the separate [jetmax_control repository](https://github.com/sssxy-Mr2p5pi/jetmax_control/pull/2), run `python3 scripts/package_plugins.py`. Install `dist/worldstate.zip` through the EX plugin manager. Version 0.4.0 requires the shared clock and input API. Preserve the ROS bindings, topic permissions and view assignments when upgrading.

The plugin exposes `camera1` and `camera2` for raw frames. The outputs `camera1_annotated` and `camera2_annotated` require matching detection results. The plugin also provides the existing snapshot, health and D04 interfaces. Only the YOLO plugin runs inference. A ROS receipt timestamp alone does not qualify an image for the post-action check below.

## Marked images after an action

1. Configure the embedded YOLO worker with a local YOLOv8 segmentation model.
2. Enable `publish_topics` and select the `.annotated_packet` topic.
3. Select `image`, `objects[].track_id` and the required detection fields.
4. Assign the view to **EX 决策模型**. For A.E.B. access, also select **原会话助手**.

The worker retains the original image in `.raw_packet`. The marked image uses the full instance contours. The `mask_polygon` field contains up to 32 points per object. The worker matches same-class boxes by overlap between adjacent frames. Use the worker epoch with each ID. Occlusion or crossing objects can change the match.

EX keeps the last 64 terminal results in memory. It offers up to four results for the current task and selected goals. The next model request can include the result message and an exact image reference. OpenAI JSON can request the image. Jev and Laya receive the result and reference as data. The original terminal snapshot remains unchanged.

EX accepts the first eligible marked sample that it observes within three seconds of the commit. The frame read must start after the commit. If the camera buffers frames, this check cannot prove when the camera exposed the frame. The control path does not wait for images. A result does not authorize motion or establish physical success.
