# Online upgrade safety

The online upgrade API accepts component image changes and verifies their rollout. An Accepted result only records an accepted image request; completion requires target-image, controller-generation and owned Pod evidence. Any component or region failure must remain visible to the caller.

## In-memory MQ boundary

`rbd-mq` stores queued messages in process memory. Replacing or restarting that process can discard messages that have not been consumed. Pausing consumers does not preserve that memory and can leave messages queued.

The online upgrade endpoint refuses a different MQ image with HTTP 409 and `bean.preflight_code=MQ_REPLACEMENT_REQUIRES_MAINTENANCE`. It refuses the entire requested image batch before patching any component. If the existing MQ image cannot be read, it returns HTTP 502 and `MQ_INSPECTION_FAILED`, also without any image patch. Keep the current MQ reference in the request, or omit MQ, when upgrading the other supported components. Equivalent Docker references are accepted without rewriting the stored MQ image string, since even an alias-only template change could restart the broker.

MQ replacement requires a separately reviewed maintenance procedure: stop new producers, let existing work finish, establish reliable evidence for all queued and in-flight work, and arrange recovery before replacing the broker. If that evidence cannot be established, keep the existing MQ process. This endpoint provides no override based on a user-supplied assertion or a single metric sample.

## Official 6.12 limitation

The official `v6.12.0-release` source tag (`b75eabebf676b0a7bd5ed3956ba122e199ea2f3c`) enqueues and dequeues under `queueKey(topic)`, but its `MessageQueueSize(topic)` reads an unprefixed key. Therefore a zero `acp_mq_queue_message_number{topic=...}` from that broker does not prove an empty queue. Its HTTP and gRPC topic-list operations do not expose a reliable queue-length alternative. HTTP `GET /mq/{topic}` and gRPC Dequeue remove messages and must never be used as inspection probes.

The corrected `MessageQueueSize` reads the same prefixed key without consuming messages. It is a point-in-time count for one broker's queued work, not an inventory of in-flight tasks, a producer fence or a durability guarantee. Do not replace an old broker first to obtain the corrected metric: doing so can lose the very work being inspected. Legacy drain support remains unproven unless an independent maintenance procedure supplies trustworthy evidence.
