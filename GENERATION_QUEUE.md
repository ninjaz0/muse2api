# Independent queue and generation timeouts

Image/video generation budgets start only after acquiring both a concurrency slot and an account. Initial slot/account waits and retry-account waits consume the separate queue budget, not generation time.

The account-pool panel exposes the independent queue timeout. Authenticated `GET/PUT /admin/generation-queue` reads or saves `{ "queue_timeout": 3600 }` in `data/generation-queue.json`; `0` means unlimited waiting. A changed queue timeout applies to new jobs. Existing image/video generation-timeout settings remain unchanged.

Task records retain account, attempt, original error, queue duration, generation-only elapsed time and total elapsed time. An original upstream failure is not overwritten when the retry deadline expires. Old task records retain their historical duration display.

Video tasks are asynchronous. For images that may wait longer than an HTTP client timeout, use `/v1/images/tasks` and poll the existing task ID; do not resubmit merely because a polling request timed out.

`MUSE2API_CONCURRENCY=auto` is the default. Each enabled account with a session and no confirmed authentication rejection supplies one shared slot, up to the Muse plugin ceiling of 16. New accounts and recovered sessions can start queued work without a restart. Reducing the pool lets active jobs finish and pauses new work until occupancy falls below capacity. An explicit positive integer keeps a manual ceiling. The asynchronous image endpoint still accepts at most eight unfinished image tasks.

Console session checks and quota queries can use spare browser capacity even when all eligible accounts are busy. They still respect the 16-slot ceiling in auto mode, any explicit numeric ceiling, and exclusive access to the account being checked.

Authenticated `GET /v1/queue` reports the shared capacity for images and videos. Capacity is the smaller of the concurrency limit and the number of dispatchable accounts. The response contains only `capacity`, `maintenance` (slots busy with other work, including synchronous requests), and `tasks` (queued or processing task IDs and kinds). Schedulers should match their own IDs before accounting for other submissions. The admin console shows the mode, capacity, eligible account count and ceiling in the queue section.

An explicit failure in the current assistant reply yields `media_generation_failed`. A confirmed submission without a verifiable result by its deadline yields `media_result_timeout`. An unreadable file or mismatched media type yields `media_delivery_failed`. These terminal outcomes do not trigger another submission.
