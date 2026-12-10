# Online upgrade safety

The online upgrade API accepts component image changes and verifies their rollout. An Accepted result only records an accepted image request; completion requires target-image, controller-generation and owned Pod evidence. Any component or region failure must remain visible to the caller.

## In-memory MQ boundary

`rbd-mq` stores queued messages in process memory. Replacing or restarting that process can discard messages that have not been consumed. Pausing consumers does not preserve that memory and can leave messages queued.

The online upgrade endpoint refuses a different MQ image with HTTP 409 and `bean.preflight_code=MQ_REPLACEMENT_REQUIRES_MAINTENANCE`. It refuses the entire requested image batch before patching any component. If the existing MQ image cannot be read, it returns HTTP 502 and `MQ_INSPECTION_FAILED`, also without any image patch. Keep the current MQ reference in the request, or omit MQ, when upgrading the other supported components. Equivalent Docker references are accepted without rewriting the stored MQ image string, since even an alias-only template change could restart the broker.

MQ replacement requires a separately reviewed maintenance procedure: stop new producers, let existing work finish, establish reliable evidence for all queued and in-flight work, and arrange recovery before replacing the broker. If that evidence cannot be established, keep the existing MQ process. This endpoint provides no override based on a user-supplied assertion or a single metric sample.

## Official 6.12 limitation

The official `v6.12.0-release` source tag (`b75eabebf676b0a7bd5ed3956ba122e199ea2f3c`) enqueues and dequeues under `queueKey(topic)`, but its `MessageQueueSize(topic)` reads an unprefixed key. Therefore a zero `acp_mq_queue_message_number{topic=...}` from that broker does not prove an empty queue. Its HTTP and gRPC topic-list operations do not expose a reliable queue-length alternative. HTTP `GET /mq/{topic}` and gRPC Dequeue remove messages and must never be used as inspection probes.

The corrected `MessageQueueSize` reads the same prefixed key without consuming messages. It is a point-in-time count for one broker's queued work, not an inventory of in-flight tasks, a producer fence or a durability guarantee. Do not replace an old broker first to obtain the corrected metric: doing so can lose the very work being inspected. Legacy drain support remains unproven unless an independent maintenance procedure supplies trustworthy evidence.

## Optional regional Console targets

A region managed through an external Console can legitimately omit its own `rbd-app-ui` CR and Deployment. The online planner only omits this optional target when trusted, versioned observations in the region's configured namespace confirm that both resources are absent. Nonempty subsets of the known platform roles are supported. Requested API, worker and chaos targets cannot be omitted, and unrequested roles are never inserted. A UI-only request with no applicable regional target is rejected with NO_APPLICABLE_TARGETS instead of reporting an empty upgrade as completed. A declared but missing/unhealthy workload, read failure, incomplete observation or unsupported legacy protocol cannot be treated as an uninstalled Console.

The existing upgrade status route supports a read-only `planning=true` observation. Console snapshots the authorized enterprise region set, observes and validates every region, and only then starts image updates. A failure in any region's planning produces zero upgrade POSTs across the whole set. The original flat image map remains the intent; responses explicitly record each region's actual targets and the sole permitted omission reason, `not_managed_in_region` for `rbd-app-ui`.

The UI first uses the existing Console upgrade route in read-only planning mode to confirm support before sending the unchanged flat POST body. An older Console or Core without this planning protocol is rejected before the new client writes. This does not establish support for an automatic first-request upgrade from an unmodified 6.12 control plane; upgrade that control plane through a separately validated maintenance path first.

Plan recovery must validate the original version image map and complete region set against fresh trusted inputs, discard saved completion flags, and poll each region's actual targets again. A formerly omitted UI appearing later, or a changed namespace, invalidates that omission's completion proof. A successful preview followed by a lost POST response is an unconfirmed operation: the client must not infer which writes happened, invent acceptance, infer an omitted UI, or retry the POST automatically.

Planning is an observation followed by ordinary component updates, not a transaction or topology lock across regions. Concurrent topology or controller changes may still make a later update or verification fail. A regional completion only covers the explicit actual targets; it does not upgrade an external Console process that none of those regions manages.
