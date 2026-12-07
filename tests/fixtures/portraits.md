# Synthetic profile photos

Source: [Random User photos](https://randomuser.me/photos), from the authorized UI Faces collection ([copyright notice](https://randomuser.me/copyright), [archived terms](https://web.archive.org/web/20160811185628/http://uifaces.com/faq)). Use only with fictional names on the local synthetic fixture. No photos or remote image requests in shipped UI.

For files `01.jpg` through `30.jpg`, download `https://randomuser.me/api/portraits/{group}/{n}.jpg`, with `women` for odd `n` and `men` for even `n`, and save in an external directory. Pass that directory to `python -m tests.stage4_fixture avatars <fixture-metadata> <portrait-directory>` with the migrated synthetic database selected. The command checks all synthetic account IDs and does not replace existing uploads.
