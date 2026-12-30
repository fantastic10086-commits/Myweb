// Run with Playwright and a local Chromium installation. Intercept clipboard
// writes so the test never overwrites the user's clipboard.
const { chromium } = require('playwright');
const fs = require('node:fs');
const assert = require('node:assert/strict');

(async () => {
    const browser = await chromium.launch({executablePath: process.env.CHROME_PATH || undefined});
    try {
        const page = await browser.newPage();
        page.setDefaultTimeout(5000);
        const source = fs.readFileSync('templates/products.html', 'utf8');
        const preview = source.slice(source.indexOf('<div class="modal fade" id="productImageModal"'),
            source.indexOf('var editModeActive'));
        await page.route('https://test.invalid/**', route => route.fulfill({
            contentType: 'text/html; charset=utf-8',
            body: '<div id="productTbody"><button class="product-image-preview"><img alt="test"></button></div>' +
                '<script>window.bootstrap={Modal:{getOrCreateInstance:()=>({show(){}})}};</script>' +
                preview + '</script>'
        }));
        await page.goto('https://test.invalid/');
        await page.evaluate(() => {
            const original = document.createElement('canvas');
            original.width = 640;
            original.height = 400;
            const ctx = original.getContext('2d');
            ctx.fillStyle = '#dd2222';
            ctx.fillRect(0, 0, 640, 400);
            document.querySelector('.product-image-preview').dataset.imageUrl = original.toDataURL('image/webp');
            navigator.clipboard.write = async ([item]) => {
                if (window.deny) throw new Error('denied');
                const blob = await item.getType('image/png');
                const bitmap = await createImageBitmap(blob);
                ctx.clearRect(0, 0, 640, 400);
                ctx.drawImage(bitmap, 0, 0);
                window.result = [item.types, blob.type, bitmap.width, bitmap.height,
                    ctx.getImageData(320, 200, 1, 1).data[0]];
            };
        });
        const copy = page.locator('#copyProductImage');
        assert(await copy.isDisabled());
        await page.click('.product-image-preview');
        await copy.click();
        await page.getByText('已复制 PNG 图片').waitFor();
        const [types, mime, width, height, red] = await page.evaluate(() => window.result);
        assert.deepEqual([types, mime, width, height], [['image/png'], 'image/png', 640, 400]);
        assert(red > 210 && red < 230);
        await page.evaluate(() => { window.deny = true; });
        await copy.click();
        await page.getByText('复制失败', {exact:false}).waitFor();
        assert(await copy.isEnabled());
        await page.dispatchEvent('#productImageModal', 'hidden.bs.modal');
        assert(await copy.isDisabled());
        console.log('PASS: PNG-only payload, original dimensions, pixel, denial, reset');
    } finally {
        await browser.close();
    }
})().catch(err => { console.error(err); process.exitCode = 1; });
