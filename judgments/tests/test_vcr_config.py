from config.vcr_config import cassette_name_for_request


def test_cassette_name_ignores_waffle_flag_overrides():
    assert cassette_name_for_request(
        "GET",
        "/results",
        "query=Imperial&document_list_queue=1",
    ) == cassette_name_for_request("GET", "/results", "query=Imperial")
