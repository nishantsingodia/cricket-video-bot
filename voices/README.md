# Voice Cloning Reference Audio

Drop a 10–30 second clean WAV or MP3 file here of your desired narrator voice.

Then run with:
  python main.py --match "..." --cricinfo-url "..." --reference-voice voices/my_voice.wav

## Tips for best results
- Use a quiet room recording (no background music or crowd noise)
- 16 kHz or higher sample rate
- Single speaker only
- 15–30 seconds gives best cloning accuracy
- The speaker's emotion in the reference clip affects the output style

## Good Indian voice sources for cloning
- Record yourself speaking 20 seconds of cricket commentary
- Use any Indian YouTube commentary clip (downloaded for personal/non-commercial use)
- Ravi Shastri, Harsha Bhogle, Sanjay Manjrekar commentary clips work well

## Supported formats
.wav, .mp3 (XTTS v2 supports both)
