# Third-party notices

This file identifies third-party material used in MagpieX and software that
operators install separately. Each component retains its own terms.

## WeChat iLink protocol reference

The Python adapter follows the wire behavior documented by Tencent's
[openclaw-weixin](https://github.com/Tencent/openclaw-weixin),
package `@tencent-weixin/openclaw-weixin` version 2.4.10. The gateway does
not require the OpenClaw runtime. The upstream notice follows.

```text
Tencent is pleased to support the open source community by making openclaw-weixin available.

Copyright (C) 2026 Tencent.  All rights reserved.

openclaw-weixin is licensed under the MIT.


Terms of the MIT:
--------------------------------------------------------------------
Permission is hereby granted, free of charge, to any person obtaining
a copy of this software and associated documentation files (the
"Software"), to deal in the Software without restriction, including
without limitation the rights to use, copy, modify, merge, publish,
distribute, sublicense, and/or sell copies of the Software, and to
permit persons to whom the Software is furnished to do so, subject to
the following conditions:

The above copyright notice and this permission notice shall be
included in all copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND,
EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF
MERCHANTABILITY, FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT.
IN NO EVENT SHALL THE AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY
CLAIM, DAMAGES OR OTHER LIABILITY, WHETHER IN AN ACTION OF CONTRACT,
TORT OR OTHERWISE, ARISING FROM, OUT OF OR IN CONNECTION WITH THE
SOFTWARE OR THE USE OR OTHER DEALINGS IN THE SOFTWARE.
```

## Artwork and sample document

The MagpieX SVGs contain lettering converted to outlines. No installable font
files accompany the artwork. Both typefaces use the
[SIL Open Font License 1.1](https://openfontlicense.org/open-font-license-official-text/).

- [Cormorant Garamond](https://github.com/CatharsisFonts/Cormorant).
  Copyright 2015 the Cormorant Project Authors.
- [Plus Jakarta Sans](https://github.com/tokotype/PlusJakartaSans).
  Copyright 2020 The Plus Jakarta Sans Project Authors.

`examples/sample-quote.pdf` embeds subsets of Open Sans version 1.10 made
for this document. The Regular and Bold faces contain digitized data
copyright © 2010-2011, Google Corporation. The Semibold face contains
digitized data copyright © 2011, Google Corporation. These font subsets
use the [Apache License, Version 2.0](LICENSE).

## Software installed separately

The source distribution includes manifests and build instructions. Operators
obtain packages, container layers, executables and optional speech model files
separately. The table summarizes the direct Python packages in the requirements
files. Native libraries and transitive dependencies have additional terms.

| Package | License reported by the package |
| --- | --- |
| aiohttp | Apache-2.0 AND MIT |
| cryptography | Apache-2.0 OR BSD-3-Clause |
| fastapi, standardwebhooks, pytest | MIT |
| httpx, qrcode, uvicorn | BSD-3-Clause |
| python-multipart | Apache-2.0 |
| av (PyAV) | BSD-3-Clause for the binding |
| defusedxml | PSF License |
| olefile | BSD, with additional PIL terms in `LICENSE.txt` |
| Pillow | MIT-CMU |
| pillow-heif | BSD-3-Clause source, GPLv2 wheels per `LICENSES_bundled.txt` in 1.9.0 |
| pypdfium2 | BSD-3-Clause, Apache-2.0 and bundled dependency licenses |
| silk-python | BSD as declared in its package metadata |
| xlrd | BSD, with two notices in the package's `LICENSE` |

The production build downloads [OpenAI Codex CLI](https://github.com/openai/codex)
(Apache-2.0) and extracts the executable. The optional offline speech setup
uses [faster-whisper](https://github.com/SYSTRAN/faster-whisper) and
[Systran/faster-whisper-small](https://huggingface.co/Systran/faster-whisper-small).
Media processing can also use system FFmpeg tools. The production build
installs a pillow-heif wheel separately. Its bundled library notices include
libheif and libde265 (LGPLv3) and x265 (GPLv2). Review the notices in the
exact wheel you install before redistributing an image.

Before distributing a built image or a binary bundle, inventory the actual
artifacts, include the licenses and applicable notices for the CLI, base
image, Python packages and native libraries, and meet any source distribution
or relinking obligations. Check [FFmpeg](https://ffmpeg.org/legal.html) and
the codecs compiled into the selected wheels. Keep PDFium's bundled dependency
notices and verify the SILK implementation's terms separately.
