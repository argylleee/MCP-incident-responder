# Provisional test data

These files were written by hand from the public source code of n8n 2.50.20 and Coolify 4.7.13. They were not recorded from a running system.

Before Task 4 records any failures, replace `run.json` and `deploys.json` with real responses from the lab and run the tests again. Check these points in particular:

- a failed run has `data.resultData.error`, `lastNodeExecuted`, `runData` and `workflowData.nodes`;
- the error's `httpCode` is text, and `messages` keeps the original error;
- Coolify's `configuration_hash` stays the same when only the code changes.
