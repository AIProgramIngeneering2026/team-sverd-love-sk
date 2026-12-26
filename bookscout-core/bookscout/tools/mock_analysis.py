"""Default read-only mock. No provider, network, keys or Job access."""
from bookscout.core.contracts import ToolResult


class MockAnalysisTool:
    name = "analyze_job"
    version = "1.0"
    input_schema = {
        "type": "object", "required": ["state", "result_available", "error_code"],
        "additionalProperties": False,
        "properties": {"state": {"type": "string"}, "result_available": {"type": "boolean"},
                       "error_code": {"type": ["string", "null"]}},
    }

    def execute(self, input_data, context):
        state, error = input_data["state"], input_data["error_code"]
        if state == "SUCCEEDED" and input_data["result_available"]:
            action, reason, field = "review_offers", "Просмотрите найденные предложения и сравните условия вручную.", "result_available"
        elif error in {"STORE_UNAVAILABLE", "STORE_TIMEOUT", "STORE_RESPONSE_INVALID", "STORE_SOURCES_FAILED"}:
            action, reason, field = "check_catalog", "Проверьте доступность и ответы источника перед дальнейшими действиями.", "error_code"
        elif error in {"ISBN_FORMAT_INVALID", "ISBN_CHECKSUM_INVALID", "BOOK_QUERY_INVALID"}:
            action, reason, field = "verify_isbn", "Уточните корректность ISBN вручную.", "error_code"
        else:
            action, reason, field = "manual_review", "Изучите исходное состояние задания вручную.", "state"
        return ToolResult(value={"action": action, "reason": reason,
                                 "evidence": [{"field": field, "value": input_data[field]}],
                                 "confidence": 1.0})
