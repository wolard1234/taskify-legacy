from database.access import issue_challenge


def sign_in(client, user_id):
    client.environ_base.pop("HTTP_X_CSRF_TOKEN", None)
    client.get("/login")
    with client.session_transaction() as state:
        csrf = state["csrf"]
    response = client.post("/auth/redeem", data={"csrf": csrf, "challenge": issue_challenge(user_id)})
    if response.status_code != 303 or response.location != "/":
        raise AssertionError("Synthetic user could not sign in")
    with client.session_transaction() as state:
        client.environ_base["HTTP_X_CSRF_TOKEN"] = state["csrf"]
