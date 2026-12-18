
import session_context as sc

segments = [
    {"start": 0.0, "end": 12.5, "text": "Introduction to Python"},
    {"start": 12.5, "end": 30.0, "text": "Explaining functions"},
]

result = sc.format_segments_with_duration(segments)

assert "00:00 - 00:12" in result
assert "[12.50s]" in result
assert "Explaining functions" in result

print("TEST PASSED")
print(result)
