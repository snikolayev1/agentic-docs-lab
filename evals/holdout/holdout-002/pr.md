# Check the two 401 cases separately in authenticate()

`authenticate()` folded a missing header and an unknown token into one conditional expression, so it took a second look to see that both end in the same 401. It now checks them one after the other, and both raise the same error, built by one helper.

No behavior changes.
