# 自定义壁纸与节点图标

`custom-chip.svg` 是原创几何图标，可用作模板。请只使用你有权上传的素材，单张文件不超过 6 MiB。

## 用完整 Web UI

登录后进入「主题外观 → 自定义图片」。点击「上传壁纸」，或先选择节点再点击「上传节点图标」。UI 文件选择器支持 PNG、JPEG、WebP；使用模板时可先把 SVG 导出成 PNG。若要直接上传原 SVG，请用下方 API。

## 用 `POST /api/theme/upload`

在已登录的本机 HyperADE 网页中，以下代码会添加一个临时文件选择框。选中 `custom-chip.svg` 后，将它设为 `local` 节点的图标（适用于真实本机模式；其他节点请换成实际 ID）。请求沿用当前浏览器会话，不需要复制登录凭据。

```js
const pick = document.createElement('input');
pick.type = 'file';
pick.accept = 'image/svg+xml,image/png,image/jpeg,image/webp';
pick.onchange = async () => {
  const file = pick.files[0];
  if (!file) return;
  pick.remove();
  const response = await fetch('/api/theme/upload', {
    method: 'POST',
    headers: {
      'Content-Type': file.type,
      'X-HyperADE-Filename': encodeURIComponent(file.name),
      'X-HyperADE-Theme-Kind': 'node_icon',
      'X-HyperADE-Node-Id': 'local',
    },
    body: file,
  });
  console.log(response.status, await response.json());
};
document.body.prepend(pick);
```

上传壁纸时，将 `X-HyperADE-Theme-Kind` 改为 `wallpaper`，并删除 `X-HyperADE-Node-Id`。成功返回 HTTP `201`、本地资源 `url` 和更新后的 `theme`；刷新主题页确认效果。
