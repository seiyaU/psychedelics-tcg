const artworkInput = document.querySelector("#artwork");
const canvas = document.querySelector("#crop-preview");
const context = canvas.getContext("2d");
const cropX = document.querySelector("#crop-x");
const cropY = document.querySelector("#crop-y");
const zoom = document.querySelector("#zoom");
const cropStatus = document.querySelector("#crop-status");

const cardForm = document.querySelector("#card-form");
const generateButton = document.querySelector("#generate-preview");
const previewStatus = document.querySelector("#preview-status");
const generatedCard = document.querySelector("#generated-card");
const saveButton = document.querySelector("#submit-card");
const inviteInput = document.querySelector("#card-invite");
let completedPng = null;

let artwork = null;
let drag = null;
let previewUrl = null;
let previewId = null;

function cropGeometry() {
  const baseScale = Math.max(
    canvas.width / artwork.naturalWidth,
    canvas.height / artwork.naturalHeight,
  );
  const scale = baseScale * Number(zoom.value);
  const width = artwork.naturalWidth * scale;
  const height = artwork.naturalHeight * scale;

  return {
    width,
    height,
    extraX: Math.max(0, width - canvas.width),
    extraY: Math.max(0, height - canvas.height),
  };
}

function drawCrop() {
  if (!artwork) return;

  const { width, height, extraX, extraY } = cropGeometry();
  const x = -extraX * Number(cropX.value) / 100;
  const y = -extraY * Number(cropY.value) / 100;

  context.clearRect(0, 0, canvas.width, canvas.height);
  context.drawImage(artwork, x, y, width, height);

  cropX.disabled = extraX < 1;
  cropY.disabled = extraY < 1;
}

artworkInput.addEventListener("change", async () => {
  const file = artworkInput.files[0];
  artwork = null;
  drag = null;

  context.clearRect(0, 0, canvas.width, canvas.height);
  for (const control of [cropX, cropY, zoom]) {
    control.disabled = true;
  }
  cropStatus.textContent = "";

  if (!file) return;

  const url = URL.createObjectURL(file);
  const image = new Image();

  try {
    image.src = url;
    await image.decode();

    if (artworkInput.files[0] !== file) return;

    artwork = image;
    cropX.value = 50;
    cropY.value = 50;
    zoom.value = 1;
    zoom.disabled = false;

    drawCrop();
    cropStatus.textContent = "Artwork loaded. Output size: 768 × 1024 px.";
  } catch {
    if (artworkInput.files[0] === file) {
      cropStatus.textContent = "Could not open this image. Choose a PNG or JPEG.";
    }
  } finally {
    URL.revokeObjectURL(url);
  }
});

for (const control of [cropX, cropY, zoom]) {
  control.addEventListener("input", drawCrop);
}

// ドラッグの開始位置を覚え、移動量をキャンバス上の座標に換算する。
canvas.addEventListener("pointerdown", (event) => {
  if (!artwork || drag || event.button !== 0) return;

  drag = {
    id: event.pointerId,
    x: event.clientX,
    y: event.clientY,
    cropX: Number(cropX.value),
    cropY: Number(cropY.value),
  };
  canvas.setPointerCapture(event.pointerId);
});

canvas.addEventListener("pointermove", (event) => {
  if (!drag || event.pointerId !== drag.id) return;

  const rect = canvas.getBoundingClientRect();
  const { extraX, extraY } = cropGeometry();
  const dx = (event.clientX - drag.x) * canvas.width / rect.width;
  const dy = (event.clientY - drag.y) * canvas.height / rect.height;

  if (extraX >= 1) cropX.value = drag.cropX - dx / extraX * 100;
  if (extraY >= 1) cropY.value = drag.cropY - dy / extraY * 100;

  drawCrop();
});

canvas.addEventListener("lostpointercapture", (event) => {
  if (drag?.id === event.pointerId) drag = null;
});

// 切り抜いたPNGとフォームの値をFlaskに送り、完成プレビューを表示する。
cardForm.addEventListener("submit", async (event) => {
  event.preventDefault();

  if (generateButton.disabled) return;

  if (!artwork) {
    previewStatus.textContent = "Choose an image first.";
    return;
  }

  drawCrop();
  const details = new FormData(cardForm);

  generateButton.disabled = true;
  previewId = null;
  completedPng = null;
  saveButton.disabled = true;
  generatedCard.hidden = true;
  previewStatus.textContent = "Generating card…";

  try {
    const croppedImage = await new Promise((resolve) => {
      canvas.toBlob(resolve, "image/png");
    });

    if (!croppedImage) {
      throw new Error("Could not export the cropped image.");
    }

    details.append("artwork", croppedImage, "crop.png");

    const response = await fetch("/cards/preview", {
      method: "POST",
      headers: { "X-Card-Invite": inviteInput.value.trim() },
      body: details,
    });

    if (!response.ok) {
      const error = await response.json().catch(() => ({}));
      throw new Error(error.error || "Could not generate the card.");
    }

    const newPreviewId = response.headers.get("X-Preview-ID");
    if (!newPreviewId) {
      throw new Error("The server did not return a preview ID.");
    }

    const completedImage = await response.blob();
    completedPng = completedImage;
    const newPreviewUrl = URL.createObjectURL(completedImage);

    if (previewUrl) URL.revokeObjectURL(previewUrl);
    previewUrl = newPreviewUrl;
    generatedCard.src = previewUrl;
    generatedCard.hidden = false;

    previewId = newPreviewId;
    saveButton.disabled = false;
    previewStatus.textContent = "Preview ready. Save the card shown below.";
  } catch (error) {
    previewStatus.textContent = error.message || "Could not generate the card.";
  } finally {
    generateButton.disabled = false;
  }
});

saveButton.addEventListener("click", async () => {
  if (!previewId || !completedPng || saveButton.disabled) return;

  saveButton.disabled = true;
  generateButton.disabled = true;
  previewStatus.textContent = "Saving card…";

  try {
    const submission = new FormData();
    submission.append("preview_id", previewId);
    submission.append("completed_png", completedPng, "card.png");

    const response = await fetch("/cards", {
      method: "POST",
      headers: { "X-Card-Invite": inviteInput.value.trim() },
      body: submission,
    });
    const result = await response.json().catch(() => ({}));

    if (!response.ok) {
      if (response.status === 409) 
        previewId = null;
        completedPng = null;
      throw new Error(result.error || "Could not save the card.");
    }

    previewId = null;
    completedPng = null;
    previewStatus.textContent = `Submitted for review. Card ID: ${result.id}`;
  } catch (error) {
    previewStatus.textContent = error.message || "Could not submit the card.";
  } finally {
    saveButton.disabled = !previewId;
    generateButton.disabled = false;
  }
});