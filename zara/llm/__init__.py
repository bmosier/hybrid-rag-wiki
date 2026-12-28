"""The model layer: roles bound to providers, and a log of every call.

Four roles -- embed, rerank, chat, contextualize -- and four providers --
``openai`` (any server speaking the OpenAI HTTP API), ``fastembed``
(in-process ONNX), ``hash`` (deterministic, for tests) and ``none``. Every
consumer degrades when its role is ``none``; see docs/models.md.
"""
