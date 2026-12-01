# pairwise-gallery-picker-cache

## 领域

应用开发

## 主题

相册选择器分页与解码窗口

## 说明

分页按请求序号丢弃、解码按可见窗口取消、权限按受限模式降级。

## 目录

- `mobile/__init__.py`
- `mobile/gallery.py`：15 个待实现函数，当前全部抛出 `NotImplementedError`
- `tests/test_gallery.py`：15 个参数化用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```

初始状态：15 个用例全部失败。
