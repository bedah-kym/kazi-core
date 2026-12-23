"""#217b-1b: DeepSeek and Hugging Face stream_message match create_message."""
from __future__ import annotations

import asyncio
import contextlib
import json
from unittest.mock import AsyncMock, patch

import httpx
from django.test import SimpleTestCase, override_settings

from orchestration.llm_client import LLMClient

MESSAGES = [{"role": "user", "content": "hi"}]
TOOL = {
    "name": "get_weather",
    "description": "Get the weather.",
    "input_schema": {
        "type": "object",
        "properties": {"city": {"type": "string"}},
        "required": ["city"],
    },
}


def _run(coro):
    return asyncio.run(coro)


def _client(**keys):
    client = LLMClient()
    client.anthropic_key = keys.get("anthropic")
    client.openai_key = keys.get("openai")
    client.deepseek_key = keys.get("deepseek")
    client.hf_key = keys.get("hf") or keys.get("huggingface")
    return client


async def _with_transport(transport, factory):
    async with httpx.AsyncClient(transport=transport) as http:
        with patch("orchestration.llm_client._get_http_client", return_value=http):
            return await factory()


def _sse_chunks(chunks, *, done=True, extra=b""):
    parts = [f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n" for chunk in chunks]
    if done:
        parts.append("data: [DONE]\n\n")
    return "".join(parts).encode("utf-8") + extra


def _sse_response(chunks, *, done=True, extra=b""):
    return httpx.Response(
        200,
        content=_sse_chunks(chunks, done=done, extra=extra),
        headers={"content-type": "text/event-stream"},
    )


class _ChunkedStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self._chunks = chunks

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self):
        pass


def _deepseek_fixtures():
    return [
        {
            "name": "text_stop",
            "chunks": [
                {
                    "id": "chatcmpl_text",
                    "choices": [{
                        "index": 0,
                        "delta": {"role": "assistant", "content": "Hello"},
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_text",
                    "choices": [{
                        "index": 0,
                        "delta": {"content": " world"},
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_text",
                    "choices": [{
                        "index": 0,
                        "delta": {},
                        "finish_reason": "stop",
                    }],
                },
                {
                    "id": "chatcmpl_text",
                    "choices": [],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 9},
                },
            ],
            "body": {
                "id": "chatcmpl_text",
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "Hello world"},
                    "finish_reason": "stop",
                }],
                "usage": {"prompt_tokens": 20, "completion_tokens": 9},
            },
        },
        {
            "name": "one_tool_call",
            "chunks": [
                {
                    "id": "chatcmpl_tool",
                    "choices": [{
                        "index": 0,
                        "delta": {"role": "assistant", "content": None},
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_tool",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_weather",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Nairobi"}',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_tool",
                    "choices": [{
                        "index": 0,
                        "delta": {},
                        "finish_reason": "tool_calls",
                    }],
                },
                {
                    "id": "chatcmpl_tool",
                    "choices": [],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 14},
                },
            ],
            "body": {
                "id": "chatcmpl_tool",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "call_weather",
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city":"Nairobi"}',
                            },
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 20, "completion_tokens": 14},
            },
        },
        {
            "name": "parallel_tool_calls",
            "chunks": [
                {
                    "id": "chatcmpl_parallel",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Nairobi"}',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_parallel",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 1,
                                "id": "call_2",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Mombasa"}',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_parallel",
                    "choices": [{
                        "index": 0,
                        "delta": {},
                        "finish_reason": "tool_calls",
                    }],
                },
                {
                    "id": "chatcmpl_parallel",
                    "choices": [],
                    "usage": {"prompt_tokens": 30, "completion_tokens": 18},
                },
            ],
            "body": {
                "id": "chatcmpl_parallel",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Nairobi"}',
                                },
                            },
                            {
                                "id": "call_2",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Mombasa"}',
                                },
                            },
                        ],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 30, "completion_tokens": 18},
            },
        },
        {
            "name": "split_arguments",
            "chunks": [
                {
                    "id": "chatcmpl_split",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_split",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"ci',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_split",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "function": {"arguments": 'ty":'},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_split",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "function": {"arguments": '"Nai'},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_split",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "function": {"arguments": 'robi"}'},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_split",
                    "choices": [{
                        "index": 0,
                        "delta": {},
                        "finish_reason": "tool_calls",
                    }],
                },
                {
                    "id": "chatcmpl_split",
                    "choices": [],
                    "usage": {"prompt_tokens": 25, "completion_tokens": 12},
                },
            ],
            "body": {
                "id": "chatcmpl_split",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "call_split",
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city":"Nairobi"}',
                            },
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 25, "completion_tokens": 12},
            },
        },
        {
            "name": "length_cutoff",
            "chunks": [
                {
                    "id": "chatcmpl_length",
                    "choices": [{
                        "index": 0,
                        "delta": {"content": "Once upon a"},
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_length",
                    "choices": [{
                        "index": 0,
                        "delta": {},
                        "finish_reason": "length",
                    }],
                },
                {
                    "id": "chatcmpl_length",
                    "choices": [],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 4},
                },
            ],
            "body": {
                "id": "chatcmpl_length",
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "Once upon a"},
                    "finish_reason": "length",
                }],
                "usage": {"prompt_tokens": 12, "completion_tokens": 4},
            },
        },
        {
            "name": "length_with_tool_call",
            "chunks": [
                {
                    "id": "chatcmpl_length_tool",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_len",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Nairobi"}',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_length_tool",
                    "choices": [{
                        "index": 0,
                        "delta": {},
                        "finish_reason": "length",
                    }],
                },
                {
                    "id": "chatcmpl_length_tool",
                    "choices": [],
                    "usage": {"prompt_tokens": 18, "completion_tokens": 6},
                },
            ],
            "body": {
                "id": "chatcmpl_length_tool",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "call_len",
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city":"Nairobi"}',
                            },
                        }],
                    },
                    "finish_reason": "length",
                }],
                "usage": {"prompt_tokens": 18, "completion_tokens": 6},
            },
        },
        {
            "name": "finish_reason_no_done",
            "done": False,
            "chunks": [
                {
                    "id": "chatcmpl_no_done",
                    "choices": [{
                        "index": 0,
                        "delta": {"content": "No done"},
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_no_done",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                },
                {
                    "id": "chatcmpl_no_done",
                    "choices": [],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 3},
                },
            ],
            "body": {
                "id": "chatcmpl_no_done",
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "No done"},
                    "finish_reason": "stop",
                }],
                "usage": {"prompt_tokens": 10, "completion_tokens": 3},
            },
        },
        {
            "name": "empty_tool_args",
            "chunks": [
                {
                    "id": "chatcmpl_empty_args",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_empty",
                                "type": "function",
                                "function": {"name": "get_weather", "arguments": ""},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_empty_args",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                },
                {
                    "id": "chatcmpl_empty_args",
                    "choices": [],
                    "usage": {"prompt_tokens": 15, "completion_tokens": 7},
                },
            ],
            "body": {
                "id": "chatcmpl_empty_args",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "call_empty",
                            "type": "function",
                            "function": {"name": "get_weather", "arguments": ""},
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 15, "completion_tokens": 7},
            },
        },
        {
            "name": "content_and_tool_same_chunk",
            "chunks": [
                {
                    "id": "chatcmpl_both",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "content": "Let me check.",
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_both",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Nairobi"}',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_both",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                },
                {
                    "id": "chatcmpl_both",
                    "choices": [],
                    "usage": {"prompt_tokens": 18, "completion_tokens": 10},
                },
            ],
            "body": {
                "id": "chatcmpl_both",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "Let me check.",
                        "tool_calls": [{
                            "id": "call_both",
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city":"Nairobi"}',
                            },
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 18, "completion_tokens": 10},
            },
        },
        {
            "name": "finish_reason_and_usage_same_chunk",
            "chunks": [
                {
                    "id": "chatcmpl_same",
                    "choices": [{
                        "index": 0,
                        "delta": {"content": "Done"},
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_same",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "length"}],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 3},
                },
            ],
            "body": {
                "id": "chatcmpl_same",
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "Done"},
                    "finish_reason": "length",
                }],
                "usage": {"prompt_tokens": 10, "completion_tokens": 3},
            },
        },
        {
            "name": "usage_before_finish_reason",
            "chunks": [
                {
                    "id": "chatcmpl_before",
                    "choices": [{
                        "index": 0,
                        "delta": {"content": "Hi"},
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_before",
                    "choices": [],
                    "usage": {"prompt_tokens": 11, "completion_tokens": 4},
                },
                {
                    "id": "chatcmpl_before",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                },
            ],
            "body": {
                "id": "chatcmpl_before",
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "Hi"},
                    "finish_reason": "stop",
                }],
                "usage": {"prompt_tokens": 11, "completion_tokens": 4},
            },
        },
        {
            "name": "reasoning_content_deltas",
            "chunks": [
                {
                    "id": "chatcmpl_reason",
                    "choices": [{
                        "index": 0,
                        "delta": {"reasoning_content": "Let me think...", "content": None},
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_reason",
                    "choices": [{
                        "index": 0,
                        "delta": {"reasoning_content": " more", "content": "Answer"},
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_reason",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                },
                {
                    "id": "chatcmpl_reason",
                    "choices": [],
                    "usage": {"prompt_tokens": 14, "completion_tokens": 5},
                },
            ],
            "body": {
                "id": "chatcmpl_reason",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "Answer",
                        "reasoning_content": "Let me think... more",
                    },
                    "finish_reason": "stop",
                }],
                "usage": {"prompt_tokens": 14, "completion_tokens": 5},
            },
        },
        {
            "name": "sse_split_mid_utf8",
            "split_utf8": "é",
            "chunks": [
                {
                    "id": "chatcmpl_utf8",
                    "choices": [{
                        "index": 0,
                        "delta": {"content": "héllo"},
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_utf8",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                },
                {
                    "id": "chatcmpl_utf8",
                    "choices": [],
                    "usage": {"prompt_tokens": 9, "completion_tokens": 2},
                },
            ],
            "body": {
                "id": "chatcmpl_utf8",
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "héllo"},
                    "finish_reason": "stop",
                }],
                "usage": {"prompt_tokens": 9, "completion_tokens": 2},
            },
        },
        {
            "name": "null_usage_fields",
            "chunks": [
                {
                    "id": "chatcmpl_null",
                    "choices": [{
                        "index": 0,
                        "delta": {"content": "Hello"},
                        "finish_reason": None,
                    }],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 9},
                },
                {
                    "id": "chatcmpl_null",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    "usage": None,
                },
                {
                    "id": "chatcmpl_null",
                    "choices": [],
                    "usage": {"prompt_tokens": None, "completion_tokens": None},
                },
            ],
            "body": {
                "id": "chatcmpl_null",
                "choices": [{
                    "index": 0,
                    "message": {"role": "assistant", "content": "Hello"},
                    "finish_reason": "stop",
                }],
                "usage": {"prompt_tokens": 20, "completion_tokens": 9},
            },
        },
        {
            "name": "tool_id_second_fragment",
            "chunks": [
                {
                    "id": "chatcmpl_late_id",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"ci',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_late_id",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_late",
                                "function": {"arguments": 'ty":"Nairobi"}'},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_late_id",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                },
                {
                    "id": "chatcmpl_late_id",
                    "choices": [],
                    "usage": {"prompt_tokens": 22, "completion_tokens": 11},
                },
            ],
            "body": {
                "id": "chatcmpl_late_id",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "call_late",
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city":"Nairobi"}',
                            },
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 22, "completion_tokens": 11},
            },
        },
        {
            "name": "tool_index_gap_no_ids",
            "chunks": [
                {
                    "id": "chatcmpl_gap",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Nairobi"}',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_gap",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 2,
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Mombasa"}',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_gap",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                },
                {
                    "id": "chatcmpl_gap",
                    "choices": [],
                    "usage": {"prompt_tokens": 30, "completion_tokens": 14},
                },
            ],
            "body": {
                "id": "chatcmpl_gap",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Nairobi"}',
                                },
                            },
                            {
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Mombasa"}',
                                },
                            },
                        ],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 30, "completion_tokens": 14},
            },
        },
        {
            "name": "interleaved_tool_arguments",
            "chunks": [
                {
                    "id": "chatcmpl_inter",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_0",
                                "type": "function",
                                "function": {"name": "get_weather", "arguments": '{"city":'},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_inter",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 1,
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "get_weather", "arguments": '{"city":'},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_inter",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "function": {"arguments": '"Nairobi"}'},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_inter",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 1,
                                "function": {"arguments": '"Mombasa"}'},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_inter",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                },
                {
                    "id": "chatcmpl_inter",
                    "choices": [],
                    "usage": {"prompt_tokens": 26, "completion_tokens": 16},
                },
            ],
            "body": {
                "id": "chatcmpl_inter",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_0",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Nairobi"}',
                                },
                            },
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Mombasa"}',
                                },
                            },
                        ],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 26, "completion_tokens": 16},
            },
        },
        {
            "name": "late_id_after_new_index",
            "chunks": [
                {
                    "id": "chatcmpl_late_new",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Nairobi"}',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_late_new",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 1,
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Mombasa"}',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_late_new",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_late_real",
                                "function": {"arguments": ""},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_late_new",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_late_changed",
                                "function": {"arguments": ""},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_late_new",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                },
                {
                    "id": "chatcmpl_late_new",
                    "choices": [],
                    "usage": {"prompt_tokens": 24, "completion_tokens": 13},
                },
            ],
            "body": {
                "id": "chatcmpl_late_new",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_late_real",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Nairobi"}',
                                },
                            },
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Mombasa"}',
                                },
                            },
                        ],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 24, "completion_tokens": 13},
            },
        },
        {
            "name": "tool_index_gap_out_of_order_no_ids",
            "chunks": [
                {
                    "id": "chatcmpl_ooo",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 2,
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Mombasa"}',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_ooo",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Nairobi"}',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_ooo",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                },
                {
                    "id": "chatcmpl_ooo",
                    "choices": [],
                    "usage": {"prompt_tokens": 30, "completion_tokens": 14},
                },
            ],
            "body": {
                "id": "chatcmpl_ooo",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Nairobi"}',
                                },
                            },
                            {
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Mombasa"}',
                                },
                            },
                        ],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 30, "completion_tokens": 14},
            },
        },
        {
            "name": "tool_index_out_of_order_three_no_ids",
            "chunks": [
                {
                    "id": "chatcmpl_ooo3",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 2,
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Mombasa"}',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_ooo3",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 4,
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Kisumu"}',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_ooo3",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Nairobi"}',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_ooo3",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                },
                {
                    "id": "chatcmpl_ooo3",
                    "choices": [],
                    "usage": {"prompt_tokens": 36, "completion_tokens": 20},
                },
            ],
            "body": {
                "id": "chatcmpl_ooo3",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Nairobi"}',
                                },
                            },
                            {
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Mombasa"}',
                                },
                            },
                            {
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Kisumu"}',
                                },
                            },
                        ],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 36, "completion_tokens": 20},
            },
        },
        {
            "name": "empty_name_fragment",
            "chunks": [
                {
                    "id": "chatcmpl_empty_name",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_name",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Nairobi"}',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_empty_name",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "function": {"name": "", "arguments": ""},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_empty_name",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                },
                {
                    "id": "chatcmpl_empty_name",
                    "choices": [],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 11},
                },
            ],
            "body": {
                "id": "chatcmpl_empty_name",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "call_name",
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city":"Nairobi"}',
                            },
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 20, "completion_tokens": 11},
            },
        },
        {
            "name": "missing_name_new_index",
            "chunks": [
                {
                    "id": "chatcmpl_missing_name",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_a",
                                "type": "function",
                                "function": {"arguments": '{"city":"Nairobi"}'},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_missing_name",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 1,
                                "id": "call_b",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Mombasa"}',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_missing_name",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "function": {"name": "get_weather"},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_missing_name",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                },
                {
                    "id": "chatcmpl_missing_name",
                    "choices": [],
                    "usage": {"prompt_tokens": 24, "completion_tokens": 13},
                },
            ],
            "body": {
                "id": "chatcmpl_missing_name",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_a",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Nairobi"}',
                                },
                            },
                            {
                                "id": "call_b",
                                "type": "function",
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Mombasa"}',
                                },
                            },
                        ],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 24, "completion_tokens": 13},
            },
        },
        {
            "name": "empty_name_before_delayed_id",
            "chunks": [
                {
                    "id": "chatcmpl_empty_delayed",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "function": {
                                    "name": "get_weather",
                                    "arguments": '{"city":"Nairobi"}',
                                },
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_empty_delayed",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "function": {"name": "", "arguments": ""},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_empty_delayed",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_delayed",
                                "type": "function",
                                "function": {"arguments": ""},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_empty_delayed",
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "tool_calls"}],
                },
                {
                    "id": "chatcmpl_empty_delayed",
                    "choices": [],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 11},
                },
            ],
            "body": {
                "id": "chatcmpl_empty_delayed",
                "choices": [{
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{
                            "id": "call_delayed",
                            "type": "function",
                            "function": {
                                "name": "get_weather",
                                "arguments": '{"city":"Nairobi"}',
                            },
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 20, "completion_tokens": 11},
            },
        },
    ]


def _deepseek_fixture(name):
    return next(item for item in _deepseek_fixtures() if item["name"] == name)


class DeepSeekParityTests(SimpleTestCase):
    def test_stream_message_matches_create_message_for_every_fixture(self):
        for fixture in _deepseek_fixtures():
            with self.subTest(case=fixture["name"]):
                def handler(request, fixture=fixture):
                    body = json.loads(request.content)
                    if body.get("stream"):
                        done = fixture.get("done", True)
                        if fixture.get("split_utf8"):
                            raw = _sse_chunks(fixture["chunks"], done=done)
                            marker = fixture["split_utf8"].encode("utf-8")
                            split_at = raw.index(marker) + 1
                            return httpx.Response(
                                200,
                                stream=_ChunkedStream([raw[:split_at], raw[split_at:]]),
                                headers={"content-type": "text/event-stream"},
                            )
                        return _sse_response(fixture["chunks"], done=done)
                    return httpx.Response(200, json=fixture["body"])

                client = _client(deepseek="fake-deepseek-key")  # nosec B106 - test fixture

                async def scenario():
                    created = await client.create_message(
                        messages=MESSAGES,
                        system="sys",
                        tools=[TOOL],
                        temperature=0.3,
                        max_tokens=128,
                        provider="deepseek",
                    )
                    events = [
                        event
                        async for event in client.stream_message(
                            messages=MESSAGES,
                            system="sys",
                            tools=[TOOL],
                            temperature=0.3,
                            max_tokens=128,
                            provider="deepseek",
                        )
                    ]
                    return created, events

                created, events = _run(_with_transport(httpx.MockTransport(handler), scenario))
                done = events[-1]
                self.assertEqual(done["type"], "message_done")
                self.assertEqual(done.get("id"), created.get("id"))
                self.assertEqual(done.get("content"), created["content"])
                self.assertEqual(done.get("stop_reason"), created["stop_reason"])
                self.assertEqual(done.get("usage"), created["usage"])
                visible_text = "".join(
                    block["text"] for block in created["content"]
                    if block.get("type") == "text"
                )
                streamed_text = "".join(
                    event["text"] for event in events if event["type"] == "text"
                )
                self.assertEqual(streamed_text, visible_text)

    def test_tool_call_event_types_are_emitted_and_fragments_reassembled(self):
        fixture = _deepseek_fixture("split_arguments")

        def handler(request):
            return _sse_response(fixture["chunks"])

        client = _client(deepseek="fake-deepseek-key")  # nosec B106 - test fixture

        async def scenario():
            return [
                event
                async for event in client.stream_message(
                    messages=MESSAGES,
                    system="sys",
                    tools=[TOOL],
                    provider="deepseek",
                )
            ]

        events = _run(_with_transport(httpx.MockTransport(handler), scenario))
        self.assertEqual(
            [event["type"] for event in events],
            [
                "tool_use_start",
                "tool_use_input",
                "tool_use_input",
                "tool_use_input",
                "tool_use_input",
                "tool_use_end",
                "message_done",
            ],
        )
        self.assertEqual(
            events[0],
            {"type": "tool_use_start", "id": "call_split", "name": "get_weather"},
        )
        self.assertEqual(
            "".join(event["partial_json"] for event in events if event["type"] == "tool_use_input"),
            '{"city":"Nairobi"}',
        )
        self.assertEqual(events[-2]["input"], {"city": "Nairobi"})

    def test_tool_call_ids_match_across_start_inputs_end_and_done(self):
        for name in (
            "tool_id_second_fragment",
            "tool_index_gap_no_ids",
            "interleaved_tool_arguments",
        ):
            with self.subTest(case=name):
                fixture = _deepseek_fixture(name)

                def handler(request, fixture=fixture):
                    return _sse_response(fixture["chunks"])

                client = _client(deepseek="fake-deepseek-key")  # nosec B106 - test fixture

                async def scenario():
                    return [
                        event
                        async for event in client.stream_message(
                            messages=MESSAGES,
                            system="sys",
                            tools=[TOOL],
                            provider="deepseek",
                        )
                    ]

                events = _run(_with_transport(httpx.MockTransport(handler), scenario))
                starts = [event for event in events if event["type"] == "tool_use_start"]
                inputs = [event for event in events if event["type"] == "tool_use_input"]
                ends = [event for event in events if event["type"] == "tool_use_end"]
                done = events[-1]
                blocks = [
                    block for block in done["content"] if block.get("type") == "tool_use"
                ]
                self.assertEqual([s["id"] for s in starts], [b["id"] for b in blocks])
                self.assertEqual([s["name"] for s in starts], [b["name"] for b in blocks])
                self.assertEqual([e["id"] for e in ends], [s["id"] for s in starts])
                self.assertEqual([e["name"] for e in ends], [s["name"] for s in starts])
                for event in inputs:
                    self.assertIn(event["id"], [s["id"] for s in starts])
                if name == "tool_id_second_fragment":
                    self.assertEqual([s["id"] for s in starts], ["call_late"])
                if name == "tool_index_gap_no_ids":
                    self.assertEqual([s["id"] for s in starts], ["call_0", "call_1"])

    def test_a_tool_call_never_reuses_an_id_from_an_earlier_step(self):
        """#520: without ids from the provider, every step began at ``call_0`` again."""
        def calls(given):
            return [
                {"index": n, "type": "function", "function": {"name": "get_weather", "arguments": "{}"},
                 **({"id": given} if given else {})}
                for n in range(2)
            ]

        messages = MESSAGES + [
            {"role": "assistant", "content": [
                {"type": "tool_use", "id": "call_0", "name": "get_weather", "input": {}},
                {"type": "tool_use", "id": "call_1", "name": "get_weather", "input": {}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "call_0", "content": "23C"},
                {"type": "tool_result", "tool_use_id": "call_1", "content": "24C"},
            ]},
        ]
        for given in (None, "call_1", "same"):
            def handler(request, given=given):
                if not json.loads(request.content).get("stream"):
                    return httpx.Response(200, json={"id": "r", "choices": [{
                        "message": {"tool_calls": calls(given)}, "finish_reason": "tool_calls",
                    }]})
                return _sse_response([{"id": "r", "choices": [{
                    "index": 0, "delta": {"tool_calls": calls(given)}, "finish_reason": "tool_calls",
                }]}])

            client = _client(deepseek="fake-deepseek-key")  # nosec B106 - test fixture
            request = dict(messages=messages, system="sys", tools=[TOOL], provider="deepseek")

            async def scenario():
                return await client.create_message(**request), [e async for e in client.stream_message(**request)]

            with self.subTest(given=given):
                whole, events = _run(_with_transport(httpx.MockTransport(handler), scenario))
                for content in (whole["content"], events[-1]["content"]):
                    ids = [block["id"] for block in content if block["type"] == "tool_use"]
                    self.assertEqual(len({*ids, "call_0", "call_1"}), 4, ids)
                    if given == "same":
                        self.assertEqual(ids[0], "same")
                for kind in ("tool_use_start", "tool_use_end"):
                    self.assertEqual([e["id"] for e in events if e["type"] == kind], ids)

    def test_out_of_order_late_tool_ids_and_empty_names_stay_consistent(self):
        for name in (
            "late_id_after_new_index",
            "tool_index_gap_out_of_order_no_ids",
            "tool_index_out_of_order_three_no_ids",
            "empty_name_fragment",
        ):
            with self.subTest(case=name):
                fixture = _deepseek_fixture(name)

                def handler(request, fixture=fixture):
                    return _sse_response(fixture["chunks"])

                client = _client(deepseek="fake-deepseek-key")  # nosec B106 - test fixture

                async def scenario():
                    return [
                        event
                        async for event in client.stream_message(
                            messages=MESSAGES,
                            system="sys",
                            tools=[TOOL],
                            provider="deepseek",
                        )
                    ]

                events = _run(_with_transport(httpx.MockTransport(handler), scenario))
                starts = {
                    e["id"]: e["name"] for e in events if e["type"] == "tool_use_start"
                }
                ends = {
                    e["id"]: e["name"] for e in events if e["type"] == "tool_use_end"
                }
                done = events[-1]
                blocks = {
                    b["id"]: b["name"]
                    for b in done["content"]
                    if b.get("type") == "tool_use"
                }
                inputs = [e for e in events if e["type"] == "tool_use_input"]
                self.assertEqual(starts, blocks)
                self.assertEqual(ends, blocks)
                for event in inputs:
                    self.assertIn(event["id"], starts)
                if name == "late_id_after_new_index":
                    self.assertEqual(set(starts), {"call_late_real", "call_1"})
                    self.assertNotIn("call_late_changed", starts)
                if name == "tool_index_gap_out_of_order_no_ids":
                    joined = {}
                    for event in inputs:
                        joined[event["id"]] = (
                            joined.get(event["id"], "") + event["partial_json"]
                        )
                    self.assertEqual(
                        joined,
                        {
                            "call_0": '{"city":"Nairobi"}',
                            "call_1": '{"city":"Mombasa"}',
                        },
                    )
                if name == "tool_index_out_of_order_three_no_ids":
                    joined = {}
                    for event in inputs:
                        joined[event["id"]] = (
                            joined.get(event["id"], "") + event["partial_json"]
                        )
                    self.assertEqual(
                        joined,
                        {
                            "call_0": '{"city":"Nairobi"}',
                            "call_1": '{"city":"Mombasa"}',
                            "call_2": '{"city":"Kisumu"}',
                        },
                    )
                if name == "empty_name_fragment":
                    self.assertEqual(starts, {"call_name": "get_weather"})

    def test_tool_names_are_never_frozen_none_or_empty(self):
        expected_names = {
            "missing_name_new_index": {
                "call_a": "get_weather",
                "call_b": "get_weather",
            },
            "empty_name_before_delayed_id": {
                "call_delayed": "get_weather",
            },
        }
        for name, expected in expected_names.items():
            with self.subTest(case=name):
                fixture = _deepseek_fixture(name)

                def handler(request, fixture=fixture):
                    return _sse_response(fixture["chunks"])

                client = _client(deepseek="fake-deepseek-key")  # nosec B106 - test fixture

                async def scenario():
                    return [
                        event
                        async for event in client.stream_message(
                            messages=MESSAGES,
                            system="sys",
                            tools=[TOOL],
                            provider="deepseek",
                        )
                    ]

                events = _run(_with_transport(httpx.MockTransport(handler), scenario))
                starts = {
                    e["id"]: e["name"] for e in events if e["type"] == "tool_use_start"
                }
                ends = {
                    e["id"]: e["name"] for e in events if e["type"] == "tool_use_end"
                }
                blocks = {
                    block["id"]: block["name"]
                    for block in events[-1]["content"]
                    if block.get("type") == "tool_use"
                }
                self.assertEqual(starts, expected)
                self.assertEqual(ends, expected)
                self.assertEqual(blocks, expected)

    def test_each_tool_input_carries_its_call_id_and_parallel_pieces_join_per_id(self):
        fixture = _deepseek_fixture("interleaved_tool_arguments")

        def handler(request):
            return _sse_response(fixture["chunks"])

        client = _client(deepseek="fake-deepseek-key")  # nosec B106 - test fixture

        async def scenario():
            return [
                event
                async for event in client.stream_message(
                    messages=MESSAGES,
                    system="sys",
                    tools=[TOOL],
                    provider="deepseek",
                )
            ]

        events = _run(_with_transport(httpx.MockTransport(handler), scenario))
        starts = [event for event in events if event["type"] == "tool_use_start"]
        inputs = [event for event in events if event["type"] == "tool_use_input"]
        self.assertEqual([s["id"] for s in starts], ["call_0", "call_1"])
        self.assertEqual([event["id"] for event in inputs], ["call_0", "call_1", "call_0", "call_1"])
        joined = {}
        for event in inputs:
            joined[event["id"]] = joined.get(event["id"], "") + event["partial_json"]
        self.assertEqual(
            joined,
            {"call_0": '{"city":"Nairobi"}', "call_1": '{"city":"Mombasa"}'},
        )

    def test_missing_usage_estimates_tokens_and_marks_usage(self):
        chunks = [
            {
                "id": "chatcmpl_estimate",
                "choices": [{
                    "index": 0,
                    "delta": {"content": "Hello world"},
                    "finish_reason": None,
                }],
            },
            {
                "id": "chatcmpl_estimate",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            },
        ]
        captured = []

        def handler(request):
            captured.append(json.loads(request.content))
            return _sse_response(chunks)

        client = _client(deepseek="fake-deepseek-key")  # nosec B106 - test fixture

        async def scenario():
            return [
                event
                async for event in client.stream_message(
                    messages=MESSAGES,
                    system="sys",
                    provider="deepseek",
                )
            ]

        events = _run(_with_transport(httpx.MockTransport(handler), scenario))
        usage = events[-1]["usage"]
        self.assertIs(usage.get("estimated"), True)
        self.assertGreater(usage["input_tokens"], 0)
        self.assertEqual(
            usage["input_tokens"],
            client._estimate_tokens(json.dumps(captured[0]["messages"], default=str)),
        )
        self.assertEqual(usage["output_tokens"], client._estimate_tokens("Hello world"))

    def test_a_reply_without_a_token_count_is_never_free(self):
        """#402: the whole reply and the stream charge the same, whatever part of the count is missing."""
        call = {"id": "call_1", "type": "function", "function": {"name": "get_weather", "arguments": '{"city": "Nairobi"}'}}
        reply = "Hello world" + "get_weather" + call["function"]["arguments"]
        for name, sent, real in (
            ("none", None, {}),
            ("empty", {}, {}),
            ("zeros", {"prompt_tokens": 0, "completion_tokens": 0}, {}),
            ("not a count", {"prompt_tokens": "0", "completion_tokens": -1}, {}),
            ("prompt only", {"prompt_tokens": 12}, {"input_tokens": 12}),
            ("reply only", {"prompt_tokens": None, "completion_tokens": 9}, {"output_tokens": 9}),
        ):
            with self.subTest(usage=name):
                asked = []

                def handler(request, sent=sent, asked=asked):
                    body = json.loads(request.content)
                    asked.append(json.dumps(body["messages"]) + json.dumps(body["tools"]))
                    message = {"content": "Hello world", "tool_calls": [call]}
                    if not body.get("stream"):
                        choice = {"message": message, "finish_reason": "tool_calls"}
                        return httpx.Response(200, json={"id": "r", "choices": [choice], "usage": sent})
                    delta = dict(message, tool_calls=[dict(call, index=0)])
                    return _sse_response([
                        {"id": "r", "choices": [{"index": 0, "delta": delta, "finish_reason": "tool_calls"}]},
                        {"id": "r", "choices": [], "usage": sent},
                    ])

                client = _client(deepseek="fake-deepseek-key")  # nosec B106 - test fixture
                request = dict(messages=MESSAGES, system="sys", tools=[TOOL], provider="deepseek")

                async def scenario():
                    whole = await client.create_message(**request)
                    return whole, [event async for event in client.stream_message(**request)]

                whole, events = _run(_with_transport(httpx.MockTransport(handler), scenario))
                expected = {
                    "input_tokens": client._estimate_tokens(asked[0]),
                    "output_tokens": client._estimate_tokens(reply),
                    "estimated": True,
                    **real,
                }
                self.assertEqual(whole["usage"], expected)
                self.assertEqual(events[-1]["usage"], expected)

    def test_anthropic_and_openai_replies_without_a_token_count_are_never_free(self):
        """#516: a missing or zero count is charged an estimate; a real one, also a cached one, is kept."""
        blocks = [
            {"type": "thinking", "thinking": "Where?", "signature": "s" * 400},
            {"type": "text", "text": "Hello world"},
            {"type": "tool_use", "id": "t1", "name": "get_weather", "input": {"city": "Nairobi"}},
        ]
        call = json.dumps({"city": "Nairobi"})
        items = [
            {"type": "reasoning", "id": "r1", "encrypted_content": "e" * 4000},
            {"type": "message", "content": [{"type": "output_text", "text": "Hello world"}]},
            {"type": "function_call", "call_id": "t1", "name": "get_weather", "arguments": call},
        ]

        def anthropic(body, usage):
            if not body.get("stream"):
                return httpx.Response(200, json={"content": blocks, "stop_reason": "tool_use", "usage": usage})
            return _sse_response([
                {"type": "message_start", "message": {"id": "m", "usage": usage}},
                *({"type": "content_block_start", "index": n, "content_block": block} for n, block in enumerate(blocks[:2])),
                {"type": "content_block_start", "index": 2, "content_block": dict(blocks[2], input={})},
                {"type": "content_block_delta", "index": 2, "delta": {"type": "input_json_delta", "partial_json": call}},
                {"type": "content_block_stop", "index": 2},
                {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
                {"type": "message_stop"},
            ])

        def openai(body, usage):
            reply = {"id": "r", "status": "completed", "output": items, "usage": usage}
            return _sse_response([{"type": "response.completed", "response": reply}]) if body.get("stream") else (
                httpx.Response(200, json=reply)
            )

        cached = {"anthropic": {"cache_read_input_tokens": 7}, "openai": {"input_tokens_details": {"cached_tokens": 7}}}
        for provider, answer, asked, replied in (
            ("anthropic", anthropic, ("system", "messages", "tools"), "Where?Hello world" + "get_weather" + call),
            ("openai", openai, ("instructions", "input", "tools"), "Hello world" + "get_weather" + call),
        ):
            for name, usage, real in (
                ("none", None, {}),
                ("zeros", {"input_tokens": 0, "output_tokens": 0}, {}),
                ("not a count", {"input_tokens": "n/a", "output_tokens": -1}, {}),
                ("not a list of counts", "none", {}),
                ("reply only", {"output_tokens": 9}, {"output_tokens": 9}),
                ("cached prompt only", {"input_tokens": 0, **cached[provider]}, {"input_tokens": 0, "cache_read_input_tokens": 7}),
                ("both", {"input_tokens": 12, "output_tokens": 3}, {"input_tokens": 12, "output_tokens": 3}),
            ):
                with self.subTest(provider=provider, usage=name):
                    sent = []

                    def handler(request, usage=usage, answer=answer, sent=sent):
                        sent.append(json.loads(request.content))
                        return answer(sent[-1], usage)

                    client = _client(**{provider: "fake-key"})  # nosec B106 - test fixture
                    request = dict(messages=MESSAGES, system="sys", tools=[TOOL], provider=provider)

                    async def scenario():
                        whole = await client.create_message(**request)
                        return whole, [event async for event in client.stream_message(**request)][-1]

                    replies = _run(_with_transport(httpx.MockTransport(handler), scenario))
                    for body, reply in zip(sent, replies):
                        prompt = "".join(
                            body[part] if isinstance(body[part], str) else json.dumps(body[part]) for part in asked
                        )
                        expected = {
                            "input_tokens": client._estimate_tokens(prompt),
                            "output_tokens": client._estimate_tokens(replied), **real,
                        }
                        got = {key: value for key, value in reply["usage"].items() if value or key in expected}
                        self.assertEqual(got.pop("estimated", False), name != "both")
                        self.assertEqual(got, expected)

    def test_a_reply_cut_off_while_thinking_is_charged_its_whole_limit(self):
        """OpenAI sends that thinking encrypted, so its length says nothing."""
        cut = {
            "id": "r", "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
            "output": [{"type": "reasoning", "id": "r1", "encrypted_content": "e" * 4000}],
        }

        def handler(request):
            if not json.loads(request.content).get("stream"):
                return httpx.Response(200, json=cut)
            return _sse_response([{"type": "response.incomplete", "response": cut}])

        client = _client(openai="fake-key")  # nosec B106 - test fixture
        request = dict(messages=MESSAGES, system="sys", provider="openai", max_tokens=777)

        async def scenario():
            return await client.create_message(**request), [event async for event in client.stream_message(**request)][-1]

        whole, done = _run(_with_transport(httpx.MockTransport(handler), scenario))
        self.assertEqual((whole["usage"]["output_tokens"], done["usage"]["output_tokens"]), (777, 777))

    def test_encrypted_thinking_sent_back_to_the_provider_is_not_charged_as_text(self):
        """Its length says nothing about tokens; the provider still gets all of it."""
        def openai(secret):
            return {"id": "r", "status": "completed", "output": [
                {"type": "reasoning", "id": "r1", "encrypted_content": secret},
                {"type": "message", "content": [{"type": "output_text", "text": "Hello"}]},
            ]}

        def anthropic(secret):
            return {"stop_reason": "end_turn", "content": [
                {"type": "thinking", "thinking": "Where?", "signature": secret},
                {"type": "redacted_thinking", "data": secret},
                {"type": "text", "text": "Hello"},
            ]}

        for provider, answer in (("openai", openai), ("anthropic", anthropic)):
            with self.subTest(provider=provider):
                counts = []
                for secret in ("e" * 8, "e" * 40000):
                    sent = []

                    def handler(request, secret=secret, sent=sent, answer=answer):
                        sent.append(request.content.decode())
                        return httpx.Response(200, json=answer(secret))

                    client = _client(**{provider: "fake-key"})  # nosec B106 - test fixture

                    async def scenario(client=client, provider=provider):
                        first = await client.create_message(messages=MESSAGES, system="sys", provider=provider)
                        follow_up = [
                            *MESSAGES, {"role": "assistant", "content": first["content"]}, {"role": "user", "content": "And now?"},
                        ]
                        return await client.create_message(messages=follow_up, system="sys", provider=provider)

                    reply = _run(_with_transport(httpx.MockTransport(handler), scenario))
                    self.assertIn(secret, sent[-1])
                    counts.append(reply["usage"]["input_tokens"])
                self.assertGreater(counts[0], 0)
                self.assertEqual(counts[0], counts[1])

    def test_text_in_any_script_is_estimated_by_its_bytes(self):
        """Escaped for JSON, one Arabic letter took 6 characters, so it was charged three times too much."""
        for text, tokens in (("a" * 4000, 1000), ("\u0639" * 4000, 2000), ("\u4e2d" * 4000, 3000), ("\ud800", 1), ("", 0)):
            with self.subTest(text=text[:1]):
                self.assertEqual(LLMClient._estimate_parts([text]), tokens)
                in_json = LLMClient._estimate_parts([[text]] if text else [])
                self.assertLessEqual(abs(in_json - tokens), 1)

    def test_a_single_question_to_openai_without_a_token_count_reaches_the_hourly_limit(self):
        reply = {"id": "r", "status": "completed", "output": [
            {"type": "message", "content": [{"type": "output_text", "text": "x" * 400}]},
        ]}
        client = _client(openai="fake-key")  # nosec B106 - test fixture
        transport = httpx.MockTransport(lambda request: httpx.Response(200, json=reply))
        with patch.object(client, "_record_token_usage") as record, patch.object(
            client, "_check_token_quota", new=AsyncMock(),
        ):
            _run(_with_transport(transport, lambda: client.generate_text(
                system_prompt="s" * 400, user_prompt="q" * 4000, user_id=7, provider_preference="openai",
            )))
        [call] = record.call_args_list
        self.assertGreaterEqual(call.args[0], 1200)
        self.assertEqual(call.args[1], 7)

    def test_a_reply_that_is_only_thinking_is_charged(self):
        message = {"content": None, "reasoning_content": "t" * 400}

        def handler(request):
            if not json.loads(request.content).get("stream"):
                return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": "stop"}]})
            return _sse_response([
                {"choices": [{"index": 0, "delta": {"reasoning_content": "t" * 200}}]},
                {"choices": [{"index": 0, "delta": {"reasoning_content": "t" * 200}, "finish_reason": "stop"}]},
            ])

        client = _client(deepseek="fake-deepseek-key")  # nosec B106 - test fixture
        request = dict(messages=MESSAGES, system="sys", provider="deepseek")

        async def scenario():
            return await client.create_message(**request), [event async for event in client.stream_message(**request)][-1]

        whole, done = _run(_with_transport(httpx.MockTransport(handler), scenario))
        self.assertEqual((whole["usage"]["output_tokens"], done["usage"]["output_tokens"]), (100, 100))

    def test_a_reply_in_an_unusual_shape_is_still_answered_and_charged(self):
        """Some compatible servers send the arguments as an object, or the content as a list."""
        arguments, content = {"city": "Nairobi"}, [{"type": "text", "text": "x" * 400}]
        call = {"id": "call_1", "function": {"name": "get_weather", "arguments": arguments}}
        for usage, output in (
            ({"prompt_tokens": 12, "completion_tokens": 3}, 3),
            (None, len(json.dumps(content) + "get_weather" + json.dumps(arguments)) // 4),
        ):
            with self.subTest(usage=usage):
                def handler(request, usage=usage):
                    return httpx.Response(200, json={
                        "choices": [{"message": {"content": content, "tool_calls": [call]}, "finish_reason": "tool_calls"}],
                        "usage": usage,
                    })

                client = _client(deepseek="fake-deepseek-key")  # nosec B106 - test fixture
                result = _run(_with_transport(
                    httpx.MockTransport(handler),
                    lambda: client.create_message(messages=MESSAGES, system="sys", tools=[TOOL], provider="deepseek"),
                ))
                self.assertEqual(result["stop_reason"], "tool_use")
                self.assertEqual(result["usage"]["output_tokens"], output)
                self.assertEqual(result["content"], [
                    {"type": "text", "text": "x" * 400},
                    {"type": "tool_use", "id": "call_1", "name": "get_weather", "input": arguments},
                ])

    def test_a_full_token_count_is_kept_as_it_is(self):
        def handler(request):
            return httpx.Response(200, json={
                "choices": [{"message": {"content": "Hello"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 12, "completion_tokens": 3},
            })

        client = _client(deepseek="fake-deepseek-key")  # nosec B106 - test fixture
        result = _run(_with_transport(
            httpx.MockTransport(handler),
            lambda: client.create_message(messages=MESSAGES, system="sys", provider="deepseek"),
        ))
        self.assertEqual(result["usage"], {"input_tokens": 12, "output_tokens": 3})

    def test_partial_usage_estimates_only_missing_fields(self):
        probes = [
            ("prompt_only", {"prompt_tokens": 12, "completion_tokens": None}, 12),
            ("total_only", {"total_tokens": 30}, None),
        ]
        for name, usage_chunk, real_prompt in probes:
            with self.subTest(case=name):
                chunks = [
                    {
                        "id": "chatcmpl_partial_usage",
                        "choices": [{
                            "index": 0,
                            "delta": {"content": "Hello world"},
                            "finish_reason": None,
                        }],
                    },
                    {
                        "id": "chatcmpl_partial_usage",
                        "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    },
                    {
                        "id": "chatcmpl_partial_usage",
                        "choices": [],
                        "usage": usage_chunk,
                    },
                ]
                captured = []

                def handler(request, chunks=chunks):
                    captured.append(json.loads(request.content))
                    return _sse_response(chunks)

                client = _client(deepseek="fake-deepseek-key")  # nosec B106 - test fixture

                async def scenario():
                    return [
                        event
                        async for event in client.stream_message(
                            messages=MESSAGES,
                            system="sys",
                            provider="deepseek",
                        )
                    ]

                events = _run(_with_transport(httpx.MockTransport(handler), scenario))
                usage = events[-1]["usage"]
                self.assertIs(usage.get("estimated"), True)
                if real_prompt is not None:
                    self.assertEqual(usage["input_tokens"], real_prompt)
                else:
                    self.assertEqual(
                        usage["input_tokens"],
                        client._estimate_tokens(
                            json.dumps(captured[0]["messages"], default=str)
                        ),
                    )
                self.assertEqual(
                    usage["output_tokens"],
                    client._estimate_tokens("Hello world"),
                )

    @patch("orchestration.llm_client._inject_current_datetime", side_effect=lambda system: system)
    def test_stream_request_drops_thinking_blocks_and_matches_create_request(self, _mock_datetime):
        history = [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "SECRET_THOUGHT", "signature": "SECRET_SIGNATURE"},
                    {"type": "text", "text": "Checking."},
                    {
                        "type": "tool_use",
                        "id": "toolu_1",
                        "name": "get_weather",
                        "input": {"city": "Nairobi"},
                    },
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_1", "content": "sunny"},
                    {"type": "text", "text": "thanks"},
                ],
            },
        ]
        fixture = _deepseek_fixture("text_stop")
        captured = []

        def handler(request):
            body = json.loads(request.content)
            captured.append(body)
            if body.get("stream"):
                return _sse_response(fixture["chunks"])
            return httpx.Response(200, json=fixture["body"])

        client = _client(deepseek="fake-deepseek-key")  # nosec B106 - test fixture

        async def scenario():
            await client.create_message(
                messages=history,
                system="sys",
                tools=[TOOL],
                temperature=0.3,
                max_tokens=128,
                provider="deepseek",
            )
            return [
                event
                async for event in client.stream_message(
                    messages=history,
                    system="sys",
                    tools=[TOOL],
                    temperature=0.3,
                    max_tokens=128,
                    provider="deepseek",
                )
            ]

        _run(_with_transport(httpx.MockTransport(handler), scenario))
        create_body = next(body for body in captured if not body.get("stream"))
        stream_body = next(body for body in captured if body.get("stream"))
        without_stream_keys = dict(stream_body)
        self.assertIs(without_stream_keys.pop("stream", None), True)
        self.assertEqual(
            without_stream_keys.pop("stream_options", None),
            {"include_usage": True},
        )
        self.assertEqual(without_stream_keys, create_body)
        serialized = json.dumps(stream_body)
        self.assertNotIn("thinking", serialized)
        self.assertNotIn("SECRET_THOUGHT", serialized)
        self.assertNotIn("signature", serialized)
        self.assertNotIn("SECRET_SIGNATURE", serialized)
        self.assertIn("tools", stream_body)


class HuggingFaceParityTests(SimpleTestCase):
    @patch("orchestration.llm_client._inject_current_datetime", side_effect=lambda system: system)
    def test_hf_stream_matches_create_message_and_keeps_tool_note(self, _mock_datetime):
        chunks = [
            {
                "id": "chatcmpl_hf",
                "choices": [{
                    "index": 0,
                    "delta": {"role": "assistant", "content": "  Hello"},
                    "finish_reason": None,
                }],
            },
            {
                "id": "chatcmpl_hf",
                "choices": [{
                    "index": 0,
                    "delta": {"content": " world  "},
                    "finish_reason": None,
                }],
            },
            {
                "id": "chatcmpl_hf",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            },
        ]
        body = {
            "id": "chatcmpl_hf",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "  Hello world  "},
                "finish_reason": "stop",
            }],
        }
        captured = []

        def handler(request):
            request_body = json.loads(request.content)
            captured.append(request_body)
            if request_body.get("stream"):
                return _sse_response(chunks)
            return httpx.Response(200, json=body)

        client = _client(hf="fake-hf-key")  # nosec B106 - test fixture

        async def scenario():
            created = await client.create_message(
                messages=MESSAGES,
                system="sys",
                tools=[TOOL],
                temperature=0.3,
                max_tokens=128,
                provider="huggingface",
            )
            events = [
                event
                async for event in client.stream_message(
                    messages=MESSAGES,
                    system="sys",
                    tools=[TOOL],
                    temperature=0.3,
                    max_tokens=128,
                    provider="huggingface",
                )
            ]
            return created, events

        created, events = _run(_with_transport(httpx.MockTransport(handler), scenario))
        done = events[-1]
        self.assertEqual(done["type"], "message_done")
        self.assertEqual(done.get("id"), created["id"])
        self.assertEqual(done.get("content"), created["content"])
        self.assertEqual(done.get("stop_reason"), created["stop_reason"])
        self.assertEqual(done.get("usage"), created["usage"])
        self.assertEqual(done["content"], [{"type": "text", "text": "Hello world"}])
        create_body = next(b for b in captured if not b.get("stream"))
        stream_body = dict(next(b for b in captured if b.get("stream")))
        self.assertIs(stream_body.pop("stream", None), True)
        self.assertEqual(stream_body, create_body)
        self.assertIn(
            "Tool execution is currently unavailable in this mode.",
            json.dumps(stream_body),
        )

    @patch("orchestration.llm_client._inject_current_datetime", side_effect=lambda system: system)
    def test_hf_streamed_text_events_equal_message_done_text(self, _mock_datetime):
        chunks = [
            {
                "id": "chatcmpl_hf_ws",
                "choices": [{
                    "index": 0,
                    "delta": {"role": "assistant", "content": "  Hello"},
                    "finish_reason": None,
                }],
            },
            {
                "id": "chatcmpl_hf_ws",
                "choices": [{
                    "index": 0,
                    "delta": {"content": " world  "},
                    "finish_reason": None,
                }],
            },
            {
                "id": "chatcmpl_hf_ws",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            },
        ]

        def handler(request):
            return _sse_response(chunks)

        client = _client(hf="fake-hf-key")  # nosec B106 - test fixture

        async def scenario():
            return [
                event
                async for event in client.stream_message(
                    messages=MESSAGES,
                    system="sys",
                    provider="huggingface",
                )
            ]

        events = _run(_with_transport(httpx.MockTransport(handler), scenario))
        done = events[-1]
        joined = "".join(event["text"] for event in events if event["type"] == "text")
        self.assertEqual(joined, done["content"][0]["text"])
        self.assertEqual(joined, "Hello world")


class AnthropicInputIdTests(SimpleTestCase):
    def test_anthropic_tool_input_events_carry_call_id(self):
        events_in = [
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {
                    "type": "tool_use",
                    "id": "toolu_01",
                    "name": "get_weather",
                    "input": {},
                },
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": '{"city":'},
            },
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "input_json_delta", "partial_json": '"Nairobi"}'},
            },
            {"type": "content_block_stop", "index": 0},
            {
                "type": "message_delta",
                "delta": {"stop_reason": "tool_use"},
                "usage": {"output_tokens": 4},
            },
            {"type": "message_stop"},
        ]

        def handler(request):
            return _sse_response(events_in)

        client = _client(anthropic="fake-anthropic-key")  # nosec B106 - test fixture

        async def scenario():
            return [
                event
                async for event in client.stream_message(
                    messages=MESSAGES,
                    system="sys",
                    tools=[TOOL],
                    provider="anthropic",
                )
            ]

        events = _run(_with_transport(httpx.MockTransport(handler), scenario))
        start = next(event for event in events if event["type"] == "tool_use_start")
        inputs = [event for event in events if event["type"] == "tool_use_input"]
        end = next(event for event in events if event["type"] == "tool_use_end")
        self.assertEqual(start["id"], "toolu_01")
        self.assertEqual([event["id"] for event in inputs], ["toolu_01", "toolu_01"])
        self.assertEqual(
            "".join(event["partial_json"] for event in inputs),
            '{"city":"Nairobi"}',
        )
        self.assertEqual(end["id"], "toolu_01")


class StreamEndingTests(SimpleTestCase):
    def test_finish_reason_without_done_is_terminal_for_both_providers(self):
        chunks = [
            {
                "id": "chatcmpl_terminal",
                "choices": [{
                    "index": 0,
                    "delta": {"content": "Done"},
                    "finish_reason": None,
                }],
            },
            {
                "id": "chatcmpl_terminal",
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            },
        ]
        for provider in ("deepseek", "huggingface"):
            with self.subTest(provider=provider):
                def handler(request, chunks=chunks):
                    return _sse_response(chunks, done=False)

                client = _client(**{provider: "fake-key"})  # nosec B106 - test fixture

                async def collect():
                    return [
                        event
                        async for event in client.stream_message(
                            messages=MESSAGES,
                            system="sys",
                            provider=provider,
                        )
                    ]

                try:
                    events = _run(_with_transport(httpx.MockTransport(handler), collect))
                except Exception as exc:
                    self.fail(f"finish_reason without [DONE] raised: {exc}")
                self.assertEqual(events[-1]["type"], "message_done")

    def test_bad_choices_frame_is_skipped_in_stream_message_and_stream_text(self):
        chunks = [
            {
                "id": "chatcmpl_choices",
                "choices": [{
                    "index": 0,
                    "delta": {"content": "ok"},
                    "finish_reason": "stop",
                }],
            },
            {
                "id": "chatcmpl_choices",
                "choices": [],
                "usage": {"prompt_tokens": 20, "completion_tokens": 9},
            },
            {
                "id": "chatcmpl_choices",
                "choices": 1,
                "usage": {"prompt_tokens": 999, "completion_tokens": 999},
            },
            {"id": "chatcmpl_choices", "choices": None},
        ]
        for provider in ("deepseek", "huggingface"):
            with self.subTest(mode="stream_message", provider=provider):
                def handler(request, chunks=chunks):
                    return _sse_response(chunks)

                client = _client(**{provider: "fake-key"})  # nosec B106 - test fixture

                async def collect():
                    return [
                        event
                        async for event in client.stream_message(
                            messages=MESSAGES,
                            system="sys",
                            provider=provider,
                        )
                    ]

                try:
                    events = _run(_with_transport(httpx.MockTransport(handler), collect))
                except Exception as exc:
                    self.fail(f"bad choices frame raised in stream_message: {exc}")
                self.assertEqual(
                    "".join(event["text"] for event in events if event["type"] == "text"),
                    "ok",
                )
                self.assertEqual(events[-1]["type"], "message_done")
                if provider == "deepseek":
                    self.assertEqual(
                        events[-1]["usage"],
                        {"input_tokens": 20, "output_tokens": 9},
                    )
            with self.subTest(mode="stream_text", provider=provider):
                def handler(request, chunks=chunks):
                    return _sse_response(chunks)

                client = _client(**{provider: "fake-key"})  # nosec B106 - test fixture

                async def collect():
                    return [
                        chunk
                        async for chunk in client.stream_text(
                            "sys",
                            "hi",
                            provider_preference=provider,
                        )
                    ]

                try:
                    collected = _run(_with_transport(httpx.MockTransport(handler), collect))
                except Exception as exc:
                    self.fail(f"bad choices frame raised in stream_text: {exc}")
                self.assertEqual(collected, ["ok"])

    def test_new_tool_index_flushes_waiting_tool_start_before_stream_end(self):
        first_chunk = _sse_chunks(
            [
                {
                    "id": "chatcmpl_flush",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "id": "call_0",
                                "type": "function",
                                "function": {"arguments": '{"ci'},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_flush",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 1,
                                "function": {},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
                {
                    "id": "chatcmpl_flush",
                    "choices": [{
                        "index": 0,
                        "delta": {
                            "tool_calls": [{
                                "index": 0,
                                "function": {"name": "get_weather"},
                            }],
                        },
                        "finish_reason": None,
                    }],
                },
            ],
            done=False,
        )

        def handler(request):
            return httpx.Response(
                200,
                headers={"content-type": "text/event-stream"},
                stream=_FailingBodyStream(first_chunk, httpx.ReadError),
            )

        client = _client(deepseek="fake-deepseek-key")  # nosec B106 - test fixture
        emitted = []

        async def collect():
            async for event in client.stream_message(
                messages=MESSAGES,
                system="sys",
                tools=[TOOL],
                provider="deepseek",
            ):
                emitted.append(event)

        with self.assertRaises(Exception):
            _run(_with_transport(httpx.MockTransport(handler), collect))
        self.assertEqual(emitted[0]["type"], "tool_use_start")
        self.assertEqual(emitted[0]["id"], "call_0")
        self.assertEqual(emitted[0]["name"], "get_weather")
        self.assertEqual(emitted[1]["type"], "tool_use_input")
        self.assertEqual(emitted[1]["id"], "call_0")

    def test_null_tool_index_raises_provider_error(self):
        chunks = [{
            "id": "chatcmpl_null_idx",
            "choices": [{
                "index": 0,
                "delta": {
                    "tool_calls": [{
                        "index": None,
                        "id": "call_null",
                        "type": "function",
                        "function": {"name": "get_weather", "arguments": "{}"},
                    }],
                },
                "finish_reason": None,
            }],
        }]

        def handler(request):
            return _sse_response(chunks)

        client = _client(deepseek="fake-deepseek-key")  # nosec B106 - test fixture
        emitted = []

        async def collect():
            async for event in client.stream_message(
                messages=MESSAGES,
                system="sys",
                tools=[TOOL],
                provider="deepseek",
            ):
                emitted.append(event)

        with self.assertRaises(Exception) as raised:
            _run(_with_transport(httpx.MockTransport(handler), collect))
        message = str(raised.exception)
        self.assertIn("deepseek", message)
        self.assertIn("200", message)
        self.assertIn("index", message)
        self.assertNotIn("message_done", [event["type"] for event in emitted])

    def test_stream_without_terminal_marker_raises_for_both_providers(self):
        chunks = [{
            "id": "chatcmpl_cut",
            "choices": [{
                "index": 0,
                "delta": {"content": "Partial"},
                "finish_reason": None,
            }],
        }]
        for provider in ("deepseek", "huggingface"):
            with self.subTest(provider=provider):
                def handler(request, chunks=chunks):
                    return _sse_response(chunks, done=False)

                client = _client(**{provider: "fake-key"})  # nosec B106 - test fixture
                emitted = []

                async def collect():
                    async for event in client.stream_message(
                        messages=MESSAGES,
                        system="sys",
                        provider=provider,
                    ):
                        emitted.append(event)

                with self.assertRaises(Exception) as raised:
                    _run(_with_transport(httpx.MockTransport(handler), collect))
                self.assertNotIn("message_done", [event["type"] for event in emitted])
                self.assertIn(provider, str(raised.exception))

    def test_stream_http_error_names_provider_and_status_without_body(self):
        secret = "SECRET_STREAM_ERROR_BODY"  # nosec B105 - test fixture
        for provider in ("deepseek", "huggingface"):
            with self.subTest(provider=provider):
                def handler(request, secret=secret):
                    return httpx.Response(
                        429,
                        json={"error": {"message": secret}},
                        headers={"content-type": "application/json"},
                    )

                client = _client(**{provider: "fake-key"})  # nosec B106 - test fixture

                async def collect():
                    return [
                        event
                        async for event in client.stream_message(
                            messages=MESSAGES,
                            system="sys",
                            provider=provider,
                        )
                    ]

                with self.assertRaises(Exception) as raised:
                    _run(_with_transport(httpx.MockTransport(handler), collect))
                message = str(raised.exception)
                self.assertIn(provider, message)
                self.assertIn("429", message)
                self.assertNotIn(secret, message)


class _FailingBodyStream(httpx.AsyncByteStream):
    def __init__(self, first_chunk, failure_type):
        self._first_chunk = first_chunk
        self._failure_type = failure_type

    async def __aiter__(self):
        yield self._first_chunk
        raise self._failure_type("read failed")

    async def aclose(self):
        pass


class TransportFailureTests(SimpleTestCase):
    def test_read_errors_and_timeouts_raise_create_class_without_body_or_done(self):
        secret = "SECRET_MID_BODY"  # nosec B105 - test fixture
        first_chunk = _sse_chunks(
            [{
                "id": "chatcmpl_mid",
                "choices": [{
                    "index": 0,
                    "delta": {"content": "Partial"},
                    "finish_reason": None,
                }],
            }],
            done=False,
            extra=f": {secret}\n\n".encode("utf-8"),
        )
        for provider in ("deepseek", "huggingface"):
            for failure_type in (httpx.ReadError, httpx.ReadTimeout):
                with self.subTest(provider=provider, failure=failure_type.__name__):
                    def handler(request, failure_type=failure_type):
                        return httpx.Response(
                            200,
                            headers={"content-type": "text/event-stream"},
                            stream=_FailingBodyStream(first_chunk, failure_type),
                        )

                    client = _client(**{provider: "fake-key"})  # nosec B106 - test fixture

                    async def create_failure():
                        try:
                            await client.create_message(
                                messages=MESSAGES,
                                system="sys",
                                provider=provider,
                            )
                        except Exception as exc:
                            return exc
                        return None

                    async def stream_failure():
                        emitted = []
                        try:
                            async for event in client.stream_message(
                                messages=MESSAGES,
                                system="sys",
                                provider=provider,
                            ):
                                emitted.append(event)
                        except Exception as exc:
                            return exc, emitted
                        return None, emitted

                    create_exc = _run(_with_transport(
                        httpx.MockTransport(handler), create_failure,
                    ))
                    stream_exc, emitted = _run(_with_transport(
                        httpx.MockTransport(handler), stream_failure,
                    ))
                    self.assertIsNotNone(create_exc)
                    self.assertIsNotNone(stream_exc)
                    self.assertIs(type(stream_exc), type(create_exc))
                    self.assertNotIn("message_done", [event["type"] for event in emitted])
                    self.assertIn("text", [event["type"] for event in emitted])
                    self.assertNotIn(secret, str(stream_exc))
                    self.assertIn(provider, str(stream_exc))
                    self.assertIn("200", str(stream_exc))

    def test_mid_body_transport_error_keeps_request(self):
        first_chunk = _sse_chunks(
            [{
                "id": "chatcmpl_keep_request",
                "choices": [{
                    "index": 0,
                    "delta": {"content": "Partial"},
                    "finish_reason": None,
                }],
            }],
            done=False,
        )
        for provider in ("deepseek", "huggingface"):
            with self.subTest(provider=provider):
                def handler(request, first_chunk=first_chunk):
                    return httpx.Response(
                        200,
                        headers={"content-type": "text/event-stream"},
                        stream=_FailingBodyStream(first_chunk, httpx.ReadError),
                    )

                client = _client(**{provider: "fake-key"})  # nosec B106 - test fixture

                async def stream_failure():
                    emitted = []
                    try:
                        async for event in client.stream_message(
                            messages=MESSAGES,
                            system="sys",
                            provider=provider,
                        ):
                            emitted.append(event)
                    except Exception as exc:
                        return exc, emitted
                    return None, emitted

                stream_exc, _ = _run(_with_transport(
                    httpx.MockTransport(handler), stream_failure,
                ))
                self.assertIsNotNone(stream_exc)
                try:
                    request = stream_exc.request
                except RuntimeError:
                    request = None
                self.assertIsNotNone(request)
                self.assertEqual(request.method, "POST")
                self.assertIn(provider, request.url.host)
                self.assertIn(provider, str(stream_exc))

    def test_transport_error_without_request_reraises_same_class_with_redacted_message(self):
        body_marker = "SECRET_NO_REQUEST_BODY"

        class _NoRequestResponse:
            status_code = 200

            async def aiter_lines(self):
                if False:
                    yield ""
                raise httpx.ReadError(body_marker)

        class _StreamContext:
            async def __aenter__(self):
                return _NoRequestResponse()

            async def __aexit__(self, *exc):
                return False

        class _FakeClient:
            def stream(self, method, url, headers=None, json=None, timeout=None):
                return _StreamContext()

        for provider in ("deepseek", "huggingface"):
            with self.subTest(provider=provider):
                client = _client(**{provider: "fake-key"})  # nosec B106 - test fixture
                stream_exc = []

                async def stream_failure():
                    try:
                        async for event in client.stream_message(
                            messages=MESSAGES,
                            system="sys",
                            provider=provider,
                        ):
                            pass
                    except Exception as exc:
                        stream_exc.append(exc)

                async def run():
                    with patch(
                        "orchestration.llm_client._get_http_client",
                        return_value=_FakeClient(),
                    ):
                        await stream_failure()

                _run(run())
                self.assertEqual(len(stream_exc), 1)
                raised = stream_exc[0]
                self.assertEqual(type(raised), httpx.ReadError)
                message = str(raised)
                self.assertIn(provider, message)
                self.assertIn("200", message)
                self.assertNotIn(body_marker, message)
                try:
                    request = raised.request
                except RuntimeError:
                    request = None
                self.assertIsNone(request)


class _TrackedStream(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self._chunks = chunks
        self.closed = False

    async def __aiter__(self):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self):
        self.closed = True


class EarlyCloseTests(SimpleTestCase):
    def _check(self, provider, sse_bytes, style):
        client = _client(**{provider: "fake-key"})  # nosec B106 - test fixture
        streams = []

        def handler(request):
            tracked = _TrackedStream([sse_bytes])
            streams.append(tracked)
            return httpx.Response(
                200,
                stream=tracked,
                headers={"content-type": "text/event-stream"},
            )

        async def scenario():
            if style == "aclose":
                generator = client.stream_message(
                    messages=MESSAGES,
                    system="sys",
                    provider=provider,
                )
                async for event in generator:
                    if event.get("type") == "text":
                        break
                await generator.aclose()
            else:
                async with contextlib.aclosing(client.stream_message(
                    messages=MESSAGES,
                    system="sys",
                    provider=provider,
                )) as generator:
                    async for event in generator:
                        if event.get("type") == "text":
                            break
            return streams[0].closed

        closed = _run(_with_transport(httpx.MockTransport(handler), scenario))
        self.assertTrue(closed)

    def test_early_close_releases_the_http_response_for_both_providers(self):
        sse_bytes = _sse_chunks([
            {
                "id": "chatcmpl_close",
                "choices": [{
                    "index": 0,
                    "delta": {"content": "Partial"},
                    "finish_reason": None,
                }],
            },
        ])
        for style in ("aclose", "aclosing_break"):
            for provider in ("deepseek", "huggingface"):
                with self.subTest(provider=provider, style=style):
                    self._check(provider, sse_bytes, style)


class FallbackTests(SimpleTestCase):
    @override_settings(LLM_DEFAULT_PROVIDER="deepseek")
    def test_auto_routed_deepseek_does_not_fall_back_after_an_event(self):
        client = _client(
            deepseek="fake-deepseek-key",  # nosec B106 - test fixture
            hf="fake-hf-key",  # nosec B106 - test fixture
        )
        hf_calls = []
        first_chunk = _sse_chunks(
            [{
                "id": "chatcmpl_cut",
                "choices": [{
                    "index": 0,
                    "delta": {"content": "partial"},
                    "finish_reason": None,
                }],
            }],
            done=False,
        )

        def handler(request):
            if "deepseek" in request.url.host:
                return httpx.Response(
                    200,
                    headers={"content-type": "text/event-stream"},
                    stream=_FailingBodyStream(first_chunk, httpx.ReadError),
                )
            hf_calls.append(request)
            return _sse_response([{
                "id": "chatcmpl_hf",
                "choices": [{
                    "index": 0,
                    "delta": {"content": "duplicate"},
                    "finish_reason": "stop",
                }],
            }])

        emitted = []

        async def collect():
            async for event in client.stream_message(
                messages=MESSAGES,
                system="sys",
            ):
                emitted.append(event)

        with self.assertRaises(Exception) as raised:
            _run(_with_transport(httpx.MockTransport(handler), collect))
        self.assertIn("deepseek", str(raised.exception))
        self.assertIn("200", str(raised.exception))
        self.assertEqual(hf_calls, [])
        self.assertEqual(emitted, [{"type": "text", "text": "partial"}])

    @override_settings(LLM_DEFAULT_PROVIDER="deepseek")
    def test_auto_routed_deepseek_sends_tools_not_text_fallback(self):
        fixture = _deepseek_fixture("one_tool_call")
        client = _client(
            deepseek="fake-deepseek-key",  # nosec B106 - test fixture
            hf="fake-hf-key",  # nosec B106 - test fixture
        )
        captured = []
        hf_calls = []

        def handler(request):
            body = json.loads(request.content)
            if "deepseek" in request.url.host:
                captured.append(body)
                return _sse_response(fixture["chunks"])
            hf_calls.append(body)
            return _sse_response([{
                "id": "chatcmpl_hf",
                "choices": [{
                    "index": 0,
                    "delta": {"content": "downgraded"},
                    "finish_reason": "stop",
                }],
            }])

        async def scenario():
            return [
                event
                async for event in client.stream_message(
                    messages=MESSAGES,
                    system="sys",
                    tools=[TOOL],
                )
            ]

        events = _run(_with_transport(httpx.MockTransport(handler), scenario))
        self.assertEqual(hf_calls, [])
        self.assertEqual(len(captured), 1)
        stream_body = captured[0]
        self.assertIn("tools", stream_body)
        self.assertNotIn(
            "Tool execution is currently unavailable",
            json.dumps(stream_body),
        )
        self.assertEqual(events[-1]["type"], "message_done")
        self.assertEqual(events[-1]["stop_reason"], "tool_use")
        self.assertEqual(events[-1]["content"][0]["type"], "tool_use")

    @override_settings(LLM_DEFAULT_PROVIDER="deepseek")
    @patch("orchestration.llm_client._inject_current_datetime", side_effect=lambda system: system)
    def test_auto_routed_deepseek_falls_back_to_hf_with_its_tools_note(self, _mock_datetime):
        hf_chunks = [{
            "id": "chatcmpl_hf",
            "choices": [{
                "index": 0,
                "delta": {"content": "fallback text"},
                "finish_reason": "stop",
            }],
        }]
        hf_body = {
            "id": "chatcmpl_hf",
            "choices": [{
                "index": 0,
                "message": {"role": "assistant", "content": "fallback text"},
                "finish_reason": "stop",
            }],
        }
        client = _client(
            deepseek="fake-deepseek-key",  # nosec B106 - test fixture
            hf="fake-hf-key",  # nosec B106 - test fixture
        )
        hf_requests = []

        def handler(request):
            body = json.loads(request.content)
            if "deepseek" in request.url.host:
                return httpx.Response(503, json={"error": {"message": "down"}})
            hf_requests.append(body)
            if body.get("stream"):
                return _sse_response(hf_chunks)
            return httpx.Response(200, json=hf_body)

        async def scenario():
            created = await client.create_message(
                messages=MESSAGES,
                system="sys",
                tools=[TOOL],
                provider="huggingface",
            )
            events = [
                event
                async for event in client.stream_message(
                    messages=MESSAGES,
                    system="sys",
                    tools=[TOOL],
                )
            ]
            return created, events

        try:
            created, events = _run(_with_transport(httpx.MockTransport(handler), scenario))
        except Exception as exc:
            self.fail(f"auto-routed stream did not fall back: {exc}")
        self.assertEqual(events[0], {"type": "text", "text": "fallback text"})
        done = events[-1]
        self.assertEqual(done["type"], "message_done")
        self.assertEqual(done.get("content"), created["content"])
        self.assertEqual(done.get("id"), created["id"])
        create_body = next(body for body in hf_requests if not body.get("stream"))
        stream_body = dict(next(body for body in hf_requests if body.get("stream")))
        self.assertIs(stream_body.pop("stream", None), True)
        self.assertEqual(stream_body, create_body)
        self.assertIn(
            "Tool execution is currently unavailable in this mode.",
            json.dumps(stream_body),
        )
