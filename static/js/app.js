// TrustVerify Frontend Helpers
document.addEventListener("DOMContentLoaded", () => {
  const fileInput = document.querySelector('input[name="proof_image"]');
  if (fileInput) {
    fileInput.addEventListener("change", (e) => {
      const file = e.target.files[0];
      if (file && file.size > 5 * 1024 * 1024) {
        alert("ইমেজ সাইজ সর্বোচ্চ ৫ MB হতে পারবে।");
        e.target.value = "";
      }
    });
  }
});
