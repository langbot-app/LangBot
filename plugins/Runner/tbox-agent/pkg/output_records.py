"""Filter the provider history page inside the isolated SDK worker."""


def current_image_urls(page, request):
    if page.get("errorCode") != "0":
        return []
    for message in page.get("data", {}).get("messages", []):
        if (
            message.get("appId") != request["app_id"]
            or message.get("conversationId") != request["conversation_id"]
            or message.get("messageId") != request["message_id"]
            or message.get("status") != "SUCCESS"
        ):
            continue
        urls = {}
        for answer in message.get("answers", []):
            if answer.get("mediaType") != "image" or answer.get("lane", "default") not in request["lanes"]:
                continue
            if not isinstance(answer.get("url"), list):
                raise ValueError("Invalid Tbox image answer")
            for url in answer["url"]:
                if not isinstance(url, str) or not url or len(url) > 8192 or len(urls) >= 100:
                    raise ValueError("Invalid Tbox image answer")
                urls[url] = None
        return list(urls)
    return []
