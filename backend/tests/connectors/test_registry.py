import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

import giga_agent.connectors  # noqa: F401
from giga_agent.conf import reset_settings_cache
from giga_agent.connectors.gigachat import GigaChatConnector
from giga_agent.connectors.openai import OpenAIConnector
from giga_agent.connectors.registry import ConnectorRegistry
from giga_agent.connectors.tavily import TavilyConnector
from gigachat.settings import AUTH_URL as GIGACHAT_DEFAULT_AUTH_URL

GIGACHAT_PUBLIC_BASE_URL = "https://api.giga.chat/v1"
GIGACHAT_OLD_BASE_URL = "https://gigachat.devices.sberbank.ru/api/v1"


class ConnectorRegistryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        reset_settings_cache()

    def tearDown(self) -> None:
        reset_settings_cache()

    def test_registry_contains_expected_types(self):
        types = ConnectorRegistry.available_types()
        self.assertIn("openai", types)
        self.assertIn("gigachat", types)
        self.assertIn("tavily", types)

    async def test_openai_validate_and_connection_kwargs(self):
        settings = await ConnectorRegistry.validate_settings(
            "openai",
            {"api_key": "  sk-test  ", "base_url": "https://api.openai.com/v1/ "},
        )
        self.assertEqual(settings["api_key"], "sk-test")
        self.assertEqual(settings["base_url"], "https://api.openai.com/v1")

        kwargs = ConnectorRegistry.get_connection_kwargs("openai", settings)
        self.assertEqual(
            kwargs, {"api_key": "sk-test", "base_url": "https://api.openai.com/v1"}
        )

    async def test_openai_validate_requires_key_when_env_missing(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                await ConnectorRegistry.validate_settings("openai", {})

    async def test_gigachat_dev_requires_base_url(self):
        with self.assertRaises(ValueError):
            await ConnectorRegistry.validate_settings(
                "gigachat",
                {
                    "gigachat_api_type": "dev",
                    "gigachat_username": "u",
                    "gigachat_password": "p",
                },
            )

    async def test_gigachat_validate_accepts_short_aliases(self):
        settings = await ConnectorRegistry.validate_settings(
            "gigachat",
            {
                "api_type": " PROD ",
                "credentials": " token ",
                "scope": " GIGACHAT_API_CORP ",
                "base_url": "https://gigachat.example/api/ ",
                "auth_url": "https://gigachat.example/oauth/ ",
            },
        )

        self.assertEqual(
            settings,
            {
                "gigachat_api_type": "prod",
                "gigachat_credentials": "token",
                "gigachat_scope": "GIGACHAT_API_CORP",
                "gigachat_base_url": "https://gigachat.example/api",
                "gigachat_auth_url": "https://gigachat.example/oauth",
            },
        )

    async def test_gigachat_validate_rejects_preview_api_type(self):
        with self.assertRaisesRegex(
            ValueError, "gigachat_api_type must be one of: prod, dev"
        ):
            await ConnectorRegistry.validate_settings(
                "gigachat",
                {"gigachat_api_type": "preview", "gigachat_credentials": "token"},
            )

    async def test_gigachat_prod_connection_kwargs_include_default_urls(self):
        settings = await ConnectorRegistry.validate_settings(
            "gigachat",
            {"gigachat_api_type": "prod", "gigachat_credentials": "token"},
        )

        kwargs = ConnectorRegistry.get_connection_kwargs("gigachat", settings)
        self.assertEqual(
            kwargs,
            {
                "base_url": GIGACHAT_PUBLIC_BASE_URL,
                "auth_url": GIGACHAT_DEFAULT_AUTH_URL,
                "credentials": "token",
                "scope": "GIGACHAT_API_PERS",
                "streaming": True,
                "verify_ssl_certs": False,
            },
        )

    async def test_gigachat_empty_settings_use_env_mode_when_enabled(self):
        with patch.dict(
            os.environ,
            {"GIGA_AGENT_GIGACHAT_FROM_ENV": "1"},
            clear=True,
        ):
            reset_settings_cache()
            settings = await ConnectorRegistry.validate_settings("gigachat", {})
            self.assertEqual(settings, {})
            kwargs = ConnectorRegistry.get_connection_kwargs("gigachat", settings)
            self.assertEqual(
                kwargs,
                {
                    "base_url": GIGACHAT_PUBLIC_BASE_URL,
                    "streaming": True,
                    "verify_ssl_certs": False,
                },
            )

    async def test_gigachat_get_api_object_uses_public_url_in_env_mode(self):
        with patch.dict(
            os.environ,
            {"GIGA_AGENT_GIGACHAT_FROM_ENV": "1"},
            clear=True,
        ):
            reset_settings_cache()
            connector = GigaChatConnector()
            mock_llm = Mock(model="GigaChat", verify_ssl_certs=False, streaming=True)
            with patch(
                "giga_agent.connectors.gigachat.GigaChat",
                return_value=mock_llm,
            ) as mocked_llm:
                result = connector.get_api_object()

        self.assertIs(result, mock_llm)
        mocked_llm.assert_called_once_with(
            model="GigaChat",
            base_url=GIGACHAT_PUBLIC_BASE_URL,
            verify_ssl_certs=False,
            streaming=True,
        )

    async def test_gigachat_check_connection_uses_public_url_in_env_mode(self):
        with patch.dict(
            os.environ,
            {"GIGA_AGENT_GIGACHAT_FROM_ENV": "1"},
            clear=True,
        ):
            reset_settings_cache()
            connector = GigaChatConnector()
            mock_llm = AsyncMock()
            mock_llm.aget_models = AsyncMock(return_value=[])
            with patch(
                "giga_agent.connectors.gigachat.GigaChat",
                return_value=mock_llm,
            ) as mocked_llm:
                result = await connector.check_connection()

        self.assertTrue(result)
        mocked_llm.assert_called_once_with(
            base_url=GIGACHAT_PUBLIC_BASE_URL, verify_ssl_certs=False, streaming=True
        )
        mock_llm.aget_models.assert_awaited_once()

    async def test_gigachat_migrates_saved_legacy_public_url(self):
        for old_url in (GIGACHAT_OLD_BASE_URL, f"{GIGACHAT_OLD_BASE_URL}/"):
            with self.subTest(old_url=old_url):
                settings = await ConnectorRegistry.validate_settings(
                    "gigachat", {"gigachat_api_type": "prod", "base_url": old_url}
                )
                kwargs = ConnectorRegistry.get_connection_kwargs("gigachat", settings)
                self.assertEqual(kwargs["base_url"], GIGACHAT_PUBLIC_BASE_URL)
                self.assertEqual(kwargs["auth_url"], GIGACHAT_DEFAULT_AUTH_URL)

    async def test_gigachat_keeps_explicit_custom_and_dev_urls(self):
        for api_type, base_url in (
            ("prod", "https://gigachat.example/custom/v1"),
            ("prod", f"{GIGACHAT_OLD_BASE_URL}/custom"),
            ("dev", GIGACHAT_OLD_BASE_URL),
        ):
            with self.subTest(api_type=api_type, base_url=base_url):
                settings = await ConnectorRegistry.validate_settings(
                    "gigachat", {"api_type": api_type, "base_url": base_url}
                )
                kwargs = ConnectorRegistry.get_connection_kwargs("gigachat", settings)
                self.assertEqual(kwargs["base_url"], base_url)

    async def test_gigachat_env_url_migrates_legacy_but_keeps_custom(self):
        custom = "https://gigachat.example/custom/v1"
        for base_url, expected in (
            (f"{GIGACHAT_OLD_BASE_URL}/", GIGACHAT_PUBLIC_BASE_URL),
            (custom, custom),
        ):
            with self.subTest(base_url=base_url), patch.dict(
                os.environ,
                {
                    "GIGA_AGENT_GIGACHAT_FROM_ENV": "1",
                    "GIGACHAT_BASE_URL": base_url,
                },
                clear=True,
            ):
                reset_settings_cache()
                connector = GigaChatConnector()
                self.assertEqual(connector.get_connection_kwargs()["base_url"], expected)

    async def test_tavily_env_fallback(self):
        with patch.dict(os.environ, {"TAVILY_API_KEY": "tvly-env"}, clear=True):
            settings = await ConnectorRegistry.validate_settings("tavily", {})
            self.assertEqual(settings, {})
            kwargs = ConnectorRegistry.get_connection_kwargs("tavily", settings)
            self.assertEqual(kwargs, {"api_key": "tvly-env"})

    async def test_get_runtime_returns_connector_instance(self):
        runtime = await ConnectorRegistry.get_runtime(
            "openai",
            {"api_key": "  sk-test  ", "base_url": "https://api.openai.com/v1/ "},
        )
        self.assertIsInstance(runtime, OpenAIConnector)
        self.assertEqual(runtime.api_key, "sk-test")
        self.assertEqual(runtime.base_url, "https://api.openai.com/v1")

    async def test_openai_check_connection_uses_models_list(self):
        connector = OpenAIConnector(
            api_key="sk-test", base_url="https://api.openai.com/v1"
        )
        mock_client = AsyncMock()
        mock_client.models.list = AsyncMock(return_value=[])
        with patch(
            "giga_agent.connectors.openai.AsyncOpenAI",
            return_value=mock_client,
        ) as mocked_client:
            result = await connector.check_connection()

        self.assertTrue(result)
        mocked_client.assert_called_once()
        mock_client.models.list.assert_awaited_once()

    async def test_gigachat_check_connection_uses_aget_models(self):
        connector = GigaChatConnector(gigachat_api_type="prod")
        mock_llm = AsyncMock()
        mock_llm.aget_models = AsyncMock(return_value=[])
        with patch(
            "giga_agent.connectors.gigachat.GigaChat",
            return_value=mock_llm,
        ) as mocked_llm:
            result = await connector.check_connection()

        self.assertTrue(result)
        mocked_llm.assert_called_once()
        mock_llm.aget_models.assert_awaited_once()

    async def test_tavily_check_connection_uses_usage_endpoint(self):
        connector = TavilyConnector(api_key="tvly-test")
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.raise_for_status = Mock(return_value=None)
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        with patch(
            "giga_agent.connectors.tavily.httpx.AsyncClient",
            return_value=mock_client,
        ) as mocked_client:
            result = await connector.check_connection()

        self.assertTrue(result)
        mocked_client.assert_called_once_with(timeout=30.0)
        mock_client.get.assert_awaited_once_with(
            "https://api.tavily.com/usage",
            headers={"Authorization": "Bearer tvly-test"},
        )
        mock_response.raise_for_status.assert_called_once()

    async def test_tavily_check_connection_maps_401_to_value_error(self):
        connector = TavilyConnector(api_key="tvly-test")
        mock_response = Mock()
        mock_response.status_code = 401
        mock_response.raise_for_status = Mock(return_value=None)
        mock_client = AsyncMock()
        mock_client.get = AsyncMock(return_value=mock_response)
        mock_client.__aenter__.return_value = mock_client
        mock_client.__aexit__.return_value = None
        with patch(
            "giga_agent.connectors.tavily.httpx.AsyncClient",
            return_value=mock_client,
        ):
            with self.assertRaises(ValueError) as ctx:
                await connector.check_connection()

        self.assertIn("unauthorized (401)", str(ctx.exception))
