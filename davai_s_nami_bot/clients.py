import json, os, datetime
from abc import ABC, abstractmethod
from functools import lru_cache
from typing import Any, Dict, Union

import requests

from telebot import TeleBot
from telebot.types import InlineKeyboardButton, InlineKeyboardMarkup, ReplyParameters

from . import city as city_module
from . import city_context
from . import events
from . import crud

from .helper.dsn_parameters import DSNParameters
from .helper.markdown_v2 import escape_v2


def format_text(text: str, style: str = None):
    """
    Редактирование форматирования (только для ВКонтакте)
    """
    if style == "vk":
        formatted = (
            text.replace("Где:", "🏙 Где:")
            .replace("Когда:", "⏰ Когда:")
            .replace("Вход:", "💸 Вход:")
            .replace("Вход свободный", "🏄 Вход свободный")
            .replace("Билеты:", "🎟 Билеты:")
            .replace("[", "")
            .replace("]", " ")
            .replace("_", "")
            .replace("*", "")
        )

    else:
        formatted = text

    return formatted


class _CityDestinations:
    """``constants`` of a client, resolved for the current city on every access."""

    def __init__(self, platform: str, dev_falls_back_to_default: bool = False):
        self.platform = platform
        self.dev_falls_back_to_default = dev_falls_back_to_default

    def __get__(self, obj, owner=None):
        destinations = city_module.channel_destinations(self.platform)
        if self.dev_falls_back_to_default and not destinations["dev"]["destination_id"]:
            # Logs of a city without its own dev channel still reach someone.
            default = city_module.channel_destinations(
                self.platform, city_context.DEFAULT_CITY
            )
            destinations["dev"] = default["dev"]
        return destinations


def _normalize_channel_link(link):
    if not link:
        return None
    link = str(link).strip().rstrip("/")
    if link.startswith("http"):
        return link
    if link.startswith("t.me/"):
        return f"https://{link}"
    return f"https://t.me/{link.lstrip('@')}"


class BaseClient(ABC):
    constants: Dict[str, Dict[str, Union[str, int]]]
    name: str = ""
    formatter_style = ""

    def send_post(self, event: events.Event, image_path: str, environ: str = "prod"):
        text = format_text(event.post, style=self.formatter_style)

        if image_path is None or '':
            return self.send_text(
                text=text,
                **self.constants.get(environ, {}),
            )

        return self.send_image(
            text=text,
            image_path=image_path,
            **self.constants.get(environ, {}),
        )

    @abstractmethod
    def send_text(self, *args, **kwargs):
        """
        Text message
        """

    @abstractmethod
    def send_image(self, *args, **kwargs):
        """
        Image with text
        """


class Telegram(BaseClient):
    constants = _CityDestinations("telegram")
    name = "telegram_channel"
    formatter_style = None


    def __init__(self):
        self._client = TeleBot(
            token=os.environ.get("BOT_TOKEN"),
            parse_mode="MarkdownV2",
        )
        self.param = DSNParameters()

    @property
    def channel_link(self):
        info = city_module.get_city()
        link = info.channel_link if info else None
        if not link and city_context.current_city() == city_context.DEFAULT_CITY:
            link = (
                self.param.site_parameters('channel_link', last=1)
                or city_module.city_value("channel_link")
            )
        return _normalize_channel_link(link)

    def send_post(self, event: events.Event, image_path: str, environ: str = "prod"):
        message = super().send_post(event, image_path, environ=environ)
        #explored_date = datetime.datetime.now()
        crud.add_posted_event_to_dsn_bot(event, message.message_id)

        post_url = self.channel_link + f"/{message.message_id}" if self.channel_link else message.message_id
        crud.set_post_url(row_id=getattr(event, 'id', None), event_id=event.event_id, post_url=post_url)
        try:
            if event.main_category_id == 11:
                crud.add_exhibition_to_dsn_bot(event, message.message_id)
        except Exception as e:
            print("Error adding exhibition to DSN bot")
            print(e)
        return message

    @staticmethod
    def _inline_keyboard(buttons):
        """``[{"text": ..., "url"|"callback_data": ...}]`` → an inline keyboard,
        one button a row.

        Buttons cost nothing against the caption limit — Telegram counts the text
        only. A callback button on a channel post reaches the bot that sent it:
        the channel and DavaiSNami_bot share one token, so ``save_event:<id>`` is
        handled there.
        """
        if not buttons:
            return None
        markup = InlineKeyboardMarkup()
        for button in buttons:
            button = button or {}
            text, url = button.get("text"), button.get("url")
            callback = button.get("callback_data")
            if text and url:
                markup.add(InlineKeyboardButton(text=text, url=url))
            elif text and callback:
                markup.add(InlineKeyboardButton(text=text, callback_data=callback))
        return markup if markup.keyboard else None

    def pin(self, message_id: int, *, destination_id: Union[int, str]):
        """Pin a channel message silently (the bot needs the «pin messages» right)."""
        return self._client.pin_chat_message(
            destination_id, message_id, disable_notification=True
        )

    def unpin(self, message_id: int, *, destination_id: Union[int, str]):
        return self._client.unpin_chat_message(destination_id, message_id)

    def send_poll(
        self, question: str, options: list, *, destination_id: Union[int, str],
        reply_to: int = None, multiple: bool = True,
    ):
        """Anonymous poll (channels allow no other kind), as a reply when given."""
        reply = (
            ReplyParameters(message_id=reply_to, allow_sending_without_reply=True)
            if reply_to else None
        )
        return self._client.send_poll(
            destination_id,
            question,
            options,
            is_anonymous=True,
            allows_multiple_answers=multiple,
            disable_notification=True,
            reply_parameters=reply,
        )

    def send_text(self, text: str, *, destination_id: Union[int, str], buttons=None):
        return self._client.send_message(
            chat_id=destination_id,
            text=text,
            disable_web_page_preview=True,
            reply_markup=self._inline_keyboard(buttons),
        )

    def send_image(
        self, text: str, image_path: str, *, destination_id: Union[int, str],
        buttons=None,
    ):
        with open(image_path, "rb") as image_obj:
            message = self._client.send_photo(
                chat_id=destination_id,
                photo=image_obj,
                caption=text,
                reply_markup=self._inline_keyboard(buttons),
            )

        return message

    def send_rich(
        self, text: str, image_paths=None, *, destination_id: Union[int, str],
        buttons=None,
    ):
        """Send a Bot API 10.1 rich message: photos *inside* the text.

        Called over plain HTTP rather than through TeleBot: the pinned
        pyTelegramBotAPI (4.33) predates the method, and upgrading the library
        for every posting path is a bigger change than one request. Photos are
        uploaded as ``attach://`` parts — Telegram could not fetch our S3 URLs
        directly ("failed to get HTTP URL content"), which is also why ordinary
        event posts already upload bytes.
        """
        image_paths = list(image_paths or [])
        media, files, handles = [], {}, []
        try:
            for index, path in enumerate(image_paths):
                key = f"ev{index + 1}"
                handle = open(path, "rb")
                handles.append(handle)
                files[key] = handle
                media.append(
                    {"id": key, "media": {"type": "photo", "media": f"attach://{key}"}}
                )

            payload = {"markdown": text}
            if media:
                payload["media"] = media

            data = {
                "chat_id": str(destination_id),
                "rich_message": json.dumps(payload, ensure_ascii=False),
            }
            markup = self._inline_keyboard(buttons)
            if markup:
                data["reply_markup"] = markup.to_json()

            response = requests.post(
                f"https://api.telegram.org/bot{os.environ.get('BOT_TOKEN')}"
                f"/sendRichMessage",
                data=data,
                files=files or None,
                timeout=120,
            )
        finally:
            for handle in handles:
                handle.close()

        body = response.json()
        if not body.get("ok"):
            raise RuntimeError(f"sendRichMessage failed: {body.get('description')}")
        return body["result"]

    def send_file(
        self, destination_id: Union[int, str], file_path: str, mode: str = "r"
    ):
        with open(file_path, mode) as file_obj:
            message = self._client.send_document(destination_id, file_obj)

        return message


class VKRequests(BaseClient):
    """VK-client by send requests to vk-api"""

    api_base_url: str = "https://api.vk.com/"
    api_urls = dict(
        wall_post=api_base_url + "method/wall.post",
        upload_photo=api_base_url + "method/photos.getUploadServer",
        save_photo=api_base_url + "method/photos.save",
        upload_photo_wall=api_base_url + "method/photos.getWallUploadServer",
        save_photo_wall=api_base_url + "method/photos.saveWallPhoto",
    )
    constants = _CityDestinations("vk")
    name = "vk_group"
    formatter_style = "vk"

    def __init__(self):
        self._access_params = dict(
            access_token=os.environ.get("VK_TOKEN"),
            expires_in=86_400,
            user_id=os.environ.get("VK_USER_ID"),
            v=5.103,
        )

    def send_text(self, text: str, *, destination_id: Union[int, str], **kwargs):
        text = text.replace("@DavaiSNami", '@davaisnamispb')
        content = dict(
            owner_id=destination_id,
            from_group=1,
            message=text,
        )

        return _requests_post(
            url=self.api_urls["wall_post"],
            data={**self._access_params, **content},
            return_key=None,
        )

    def send_image(
        self,
        text: str,
        image_path: str,
        *,
        destination_id: Union[int, str],
    ):
        text = text.replace("@DavaiSNami", "@davaisnamispb")
        with open(image_path, "rb") as image_obj:
            attachments = self._upload_image_to_wall(destination_id, image_obj)

        return _requests_post(
            url=self.api_urls["wall_post"],
            data={
                **self._access_params,
                "owner_id": f"-{destination_id}",
                "from_group": 1,
                "message": text,
                "attachments": attachments,
            },
            return_key=None,
        )

    def _upload_image_to_wall(self, group_id: Union[int, str], image_obj: Any):
        upload_url = self._get_wall_upload_url(group_id)

        upload_images = _requests_post(
            url=upload_url,
            files={"file": image_obj},
            return_key=None,
        )

        return self._get_photo_attachments_str_wall(upload_images, group_id)

    @lru_cache()
    def _get_wall_upload_url(self, group_id: Union[int, str]):
        return _requests_post(
            url=self.api_urls["upload_photo_wall"],
            data=dict(
                group_id=group_id,
                **self._access_params,
            ),
        )["upload_url"]

    def _get_photo_attachments_str_wall(self, params: Dict[str, str], group_id):
        params["group_id"] = group_id

        upload_photos = _requests_get(
            url=self.api_urls["save_photo_wall"],
            params={**params, **self._access_params},
        )

        attachments = list()
        for photo in upload_photos:
            attachments.append(f"""photo{photo["owner_id"]}_{photo["id"]}""")

        return ",".join(attachments)


class VK:
    """
    TODO: create VK-client by open-source packages, like
    [vk_api](https://github.com/python273/vk_api) or
    [vkwave](https://github.com/fscdev/vkwave) or
    [vkbottle](https://github.com/timoniq/vkbottle)
    or others
    """

    name = ""
    constants = dict(prod={}, dev={})

    def send_text(self, *args, **kwargs):
        pass

    def send_image(self, *args, **kwargs):
        pass


class DevClient(Telegram):
    """
    Клиент для отправки сообщений в dev канал.
    """
    constants = _CityDestinations("telegram", dev_falls_back_to_default=True)

    def send_text(self, text: str):
        super().send_text(escape_v2(text), **super().constants["dev"])

    def send_file(self, path: str, mode: str = "r", with_remove: bool = False):
        super().send_file(file_path=path, mode=mode, **super().constants["dev"])

        if with_remove:
            with open(path, "r+b") as file:
                file.truncate(0)
                file.write(b"")


class Clients:
    def __init__(self):
        from .settings.settings_loader import settings

        self._clients = [Telegram()]
        if settings.vk_posting_enabled:
            self._clients.append(VKRequests())

    def send_post(self, *args, **kwargs):
        for client in self._clients:
            client.send_post(*args, **kwargs)


def _requests_get(url, params: Dict[str, Any], return_key: str = "response"):
    return _check_response(requests.get(url=url, params=params, timeout=15), return_key=return_key)


def _requests_post(
    url,
    data: Dict[str, Any] = None,
    json: Dict[str, Any] = None,
    files: Dict[str, Any] = None,
    return_key: str = "response",
):
    return _check_response(
        requests.post(url=url, data=data, json=json, files=files, timeout=30), return_key=return_key
    )


def _check_response(response: requests.Response, return_key: str):
    err_msg = ""

    if response.ok:
        data = response.json()
    else:
        raise requests.exceptions.RequestException(
            f"Response status code is {response.status_code}"
        )

    if return_key is None:
        return data

    if return_key in data:
        return data[return_key]

    raise requests.exceptions.RequestException(
        f"Key {return_key!r} not found in response:\n" f"{response.text}"
    )
