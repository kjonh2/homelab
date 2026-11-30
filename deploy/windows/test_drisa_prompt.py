import unittest

from drisa_prompt import system_prompt


class DrisaPromptTests(unittest.TestCase):
    def test_explains_runtime_managed_memory_and_real_context_measurement(self):
        prompt = system_prompt("Kiko")

        self.assertIn("PostgreSQL", prompt)
        self.assertIn("tokenizer do modelo selecionado", prompt)
        self.assertIn("50%", prompt)
        self.assertIn("cerca de 30%", prompt)
        self.assertIn("não afirmes que te lembras de um facto ausente", prompt)

    def test_does_not_claim_voice_model_can_call_hermes_docker_mcp(self):
        prompt = system_prompt("Kiko")

        self.assertIn("não é uma tool diretamente chamável pelo modelo de voz", prompt)
        self.assertIn("Só afirmes que consultaste MCP", prompt)
        self.assertIn("sandbox read-only", prompt)


if __name__ == "__main__":
    unittest.main()
