## web

Use web_targets for named environments. For a deployed or configured startup
default omit the choice. For a local build check README, scripts and lockfiles. Prefer
a declared QA script for the selected environment. Use null script for a static site.

## ios

Use ios_targets for named iOS choices. Omit default configured builds.
For other environments give repository, target and environment_name. For automatic builds
verify the Xcode project, shared scheme, configuration, app and bundle ID in pinned code.
Use relaunch for in-case persistence. Put an approved HTTPS Universal Link alone in
test_data for open_url. Never include secrets.

## android

Use configured Android builds or prebuilt apps. Omit defaults. For a named
environment supply target, repository and environment_name in android_targets.

## mock

Use kind mock only for one fresh UI target after real routes fail. Choose a safe
project test mode, local fixture or isolated stub the running QA app can actually use.
Describe how to activate and verify it in method. Use a synthetic reference.
Never simulate authentication, permission, required backend checks or a UI verdict.
If no safe method exists, retain the gap. Never alter shared settings or product code.
