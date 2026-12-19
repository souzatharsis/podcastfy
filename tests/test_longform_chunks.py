from unittest.mock import Mock

import pytest

from podcastfy.content_generator import LongFormContentGenerator


@pytest.mark.parametrize("limit, sentence_count", [(8, 15), (3, 5), (2, 9)])
def test_longform_caps_rounds_without_dropping_sentences(limit, sentence_count):
    source = " ".join(
        f"Section {index}: {'a' * 600}." for index in range(sentence_count)
    )
    chain = Mock()
    chain.invoke.return_value = "<Person1>Discussion</Person1>"
    generator = LongFormContentGenerator(
        chain, None, {"max_num_chunks": limit, "min_chunk_size": 600}
    )

    transcript = generator.generate_long_form(
        source, {"podcast_name": "Test", "podcast_tagline": "Examples"}
    )

    requests = [call.args[0] for call in chain.invoke.call_args_list]
    assert len(requests) == limit
    assert " ".join(request["input_text"] for request in requests) == source
    assert transcript.splitlines() == [chain.invoke.return_value] * limit
