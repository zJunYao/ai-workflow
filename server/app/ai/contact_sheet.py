import io

from PIL import Image, ImageDraw, ImageFont


GRID_COLUMNS = 4
GRID_CAPACITY = GRID_COLUMNS ** 2
TILE_SIZE = 256
LABEL_HEIGHT = 28
BORDER = 4


def build_contact_sheet(images):
    if not 1 <= len(images) <= GRID_CAPACITY:
        raise ValueError('网格图片数量必须为 1–16。')
    sheet = Image.new('RGB', (GRID_COLUMNS * (TILE_SIZE + BORDER) + BORDER,
                             GRID_COLUMNS * (TILE_SIZE + LABEL_HEIGHT + BORDER) + BORDER), '#69717c')
    checker = Image.new('RGB', (TILE_SIZE, TILE_SIZE), '#ffffff')
    squares = ImageDraw.Draw(checker)
    for y in range(0, TILE_SIZE, 16):
        for x in range(0, TILE_SIZE, 16):
            if (x // 16 + y // 16) % 2:
                squares.rectangle((x, y, x + 15, y + 15), fill='#e5e7eb')

    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default(size=20)
    for index, data in enumerate(images):
        x = BORDER + index % GRID_COLUMNS * (TILE_SIZE + BORDER)
        y = BORDER + index // GRID_COLUMNS * (TILE_SIZE + LABEL_HEIGHT + BORDER)
        draw.rectangle((x, y, x + TILE_SIZE - 1, y + LABEL_HEIGHT - 1), fill='#20262e')
        draw.text((x + TILE_SIZE // 2, y + LABEL_HEIGHT // 2), str(index + 1),
                  fill='white', font=font, anchor='mm')
        y += LABEL_HEIGHT
        sheet.paste(checker, (x, y))
        with Image.open(io.BytesIO(data), formats=['PNG']) as source:
            if max(source.size) > TILE_SIZE or getattr(source, 'is_animated', False):
                raise ValueError('网格仅接受不超过 256×256 的静态 PNG。')
            with source.convert('RGBA') as tile:
                tile.thumbnail((250, 250), Image.Resampling.LANCZOS)
                sheet.paste(tile, (x + (TILE_SIZE - tile.width) // 2,
                                   y + (TILE_SIZE - tile.height) // 2), tile)

    output = io.BytesIO()
    sheet.save(output, format='PNG')
    return output.getvalue()
