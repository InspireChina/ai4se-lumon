## bad_arguments

Supply a tool and a JSON object string.

## unavailable

Use only tools listed for the current task.

## qa_action

Call one tool for the current task. During execution, prefix its name with the checkpoint number and /. Encode arguments as JSON.

## unknown_guide

Unknown guide. Choose a listed topic.

## no_capability

This Capability is unavailable or disabled.

## source_context

List or read pinned source files. Compare revisions for this Jira issue with an empty query for changed paths or one relative file path for its diff. Use capability with an enabled ID, or guide with a topic: $topics

## capability_context

Read the Markdown for one enabled Workspace Capability by ID.

## ios_device

With null account_id, reconnect or relaunch with local data.$login$link$case_link

## ios_login

 Focus the matching empty login field first. Use field setup and its step number for configured fills. Use username for email. Fill passwords only in masked fields. Verify input.

## ios_link

 Use open_url for credential-free HTTPS links on listed origins.

## ios_case_link

 Set url to 'test_data' for the case link including its hidden query.

## ios_inspect

Inspect this device with get_app_state.

## ios_verify

Input sent. Verify the focused field.

## fill_web_login

Focus the login input. Fill the selected account locally. Never reveal it.

## web_filled

Filled locally. Inspect the page again.

## need_screen

Call get_app_state on the original application before any further action.

## reconnected

Reconnected. Call get_app_state on the same application.

## no_image

No image. Call get_app_state before continuing.

## uncertain

No reply from $tool. The operation may have taken effect. Call get_app_state on the same application now. Do not repeat the action. Verify the result on the fresh screen or report review.
