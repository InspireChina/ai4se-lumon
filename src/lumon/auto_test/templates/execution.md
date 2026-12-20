## start

Execute the Story plan in this turn, including data preparation, UI testing,
cleanup, coverage review and any safe follow-ups. Work through the checkpoints Lumon
returns. Use real QA data first. Verify evidence against the original acceptance criteria.
Do not wait for another user message. The current checkpoint replaces all earlier tool grants.

Use qa_action sequentially. Prefix each tool name with the current checkpoint number and /.
At checkpoint 1 use 1/<name> for a listed tool. To record the result, call 1/submit
with arguments_json containing the result object encoded as JSON.
Wait for its response before any further action. Never batch calls across checkpoints.
Submit only the current observation or decision. Do not repeat writes or invent evidence.
Do not send a final answer until Lumon returns the end of execution.

$checkpoint

## checkpoint

Checkpoint $number
$task
Submit via qa_action with tool="$number/submit". Encode the result in arguments_json.
Result schema (JSON)
$schema

## stale

Use only tools for checkpoint $number. Prefix each name with $number/.

## invalid

Submit a JSON object matching this checkpoint's result schema.

## done

End of execution. No more tools or actions. Return the final acknowledgement now.
