[CmdletBinding()]
param(
    [switch]$Help,
    [ValidateSet("Help", "Probe", "Direct", "Capture", "GuardSelfTest")]
    [string]$Mode = "Help",
    [ValidateSet("direct_smoke", "direct", "wsl_smoke", "wsl_none", "wsl_50ms")]
    [string]$Variant = "direct_smoke",
    [string]$WorkDir = (Join-Path $env:TEMP "skull-wasapi"),
    [double]$DurationSec = 10,
    [double]$DrainSec = 2,
    [double]$DrainTimeoutSec = 10,
    [double]$ReadyTimeoutSec = 7200,
    [double]$RequestTimeoutSec = 7200,
    [double]$PlaybackTimeoutSec = 1200,
    [ValidateSet("inactive", "active")]
    [string]$CaptureServiceState = "inactive",
    [string]$PythonPath = "python"
)

$ErrorActionPreference = "Stop"
$nativeSource = @"
using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading;

namespace SkullWasapi
{
    public sealed class WasapiException : Exception
    {
        public string Operation { get; private set; }
        public int WasapiHResult { get; private set; }

        public WasapiException(string operation, int hresult)
            : base(operation + " failed with HRESULT 0x" + unchecked((uint)hresult).ToString("X8"))
        {
            Operation = operation;
            WasapiHResult = hresult;
        }
    }

    [StructLayout(LayoutKind.Sequential)]
    public struct WaveFormatEx
    {
        public ushort FormatTag;
        public ushort Channels;
        public uint SamplesPerSecond;
        public uint AverageBytesPerSecond;
        public ushort BlockAlign;
        public ushort BitsPerSample;
        public ushort ExtraSize;
    }

    [StructLayout(LayoutKind.Sequential)]
    internal struct PropertyKey
    {
        public Guid FormatId;
        public uint PropertyId;
    }

    [StructLayout(LayoutKind.Sequential)]
    internal struct PropVariant
    {
        public ushort VariantType;
        public ushort Reserved1;
        public ushort Reserved2;
        public ushort Reserved3;
        public IntPtr Value;
    }

    [ComImport, Guid("A95664D2-9614-4F35-A746-DE8DB63617E6"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IMMDeviceEnumerator
    {
        [PreserveSig] int EnumAudioEndpoints(int dataFlow, uint stateMask, out IntPtr devices);
        [PreserveSig] int GetDefaultAudioEndpoint(int dataFlow, int role, out IMMDevice device);
    }

    [ComImport, Guid("D666063F-1587-4E43-81F1-B948E807363F"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IMMDevice
    {
        [PreserveSig] int Activate(ref Guid iid, uint classContext, IntPtr activationParams, [MarshalAs(UnmanagedType.IUnknown)] out object instance);
        [PreserveSig] int OpenPropertyStore(uint storageMode, out IPropertyStore propertyStore);
        [PreserveSig] int GetId([MarshalAs(UnmanagedType.LPWStr)] out string id);
        [PreserveSig] int GetState(out uint state);
    }

    [ComImport, Guid("886d8eeb-8cf2-4446-8d02-cdba1dbdcf99"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IPropertyStore
    {
        [PreserveSig] int GetCount(out uint count);
        [PreserveSig] int GetAt(uint index, out PropertyKey key);
        [PreserveSig] int GetValue(ref PropertyKey key, out PropVariant value);
        [PreserveSig] int SetValue(ref PropertyKey key, ref PropVariant value);
        [PreserveSig] int Commit();
    }

    [ComImport, Guid("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IAudioClient
    {
        [PreserveSig] int Initialize(int shareMode, uint streamFlags, long bufferDuration, long periodicity, ref WaveFormatEx format, IntPtr audioSessionGuid);
        [PreserveSig] int GetBufferSize(out uint frames);
        [PreserveSig] int GetStreamLatency(out long latency);
        [PreserveSig] int GetCurrentPadding(out uint frames);
        [PreserveSig] int IsFormatSupported(int shareMode, ref WaveFormatEx format, out IntPtr closestMatch);
        [PreserveSig] int GetMixFormat(out IntPtr format);
        [PreserveSig] int GetDevicePeriod(out long defaultPeriod, out long minimumPeriod);
        [PreserveSig] int Start();
        [PreserveSig] int Stop();
        [PreserveSig] int Reset();
        [PreserveSig] int SetEventHandle(IntPtr eventHandle);
        [PreserveSig] int GetService(ref Guid iid, out IntPtr service);
    }

    [ComImport, Guid("F294ACFC-3146-4483-A7BF-ADDCA7C260E2"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IAudioRenderClient
    {
        [PreserveSig] int GetBuffer(uint frames, out IntPtr buffer);
        [PreserveSig] int ReleaseBuffer(uint frames, uint flags);
    }

    [ComImport, Guid("C8ADBD64-E71E-48a0-A4DE-185C395CD317"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IAudioCaptureClient
    {
        [PreserveSig] int GetBuffer(out IntPtr data, out uint frames, out uint flags, out ulong devicePosition, out ulong qpcPosition);
        [PreserveSig] int ReleaseBuffer(uint frames);
        [PreserveSig] int GetNextPacketSize(out uint frames);
    }

    [ComImport, Guid("CD63314F-3FBA-4a1b-812C-EF96358728E7"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    internal interface IAudioClock
    {
        [PreserveSig] int GetFrequency(out ulong frequency);
        [PreserveSig] int GetPosition(out ulong position, out ulong qpcPosition);
        [PreserveSig] int GetCharacteristics(out uint characteristics);
    }

    public sealed class Host : IDisposable
    {
        private const int Shared = 0;
        private const uint Loopback = 0x00020000;
        private const uint BufferDataDiscontinuity = 0x1;
        private const uint BufferSilent = 0x2;
        private const uint BufferTimestampError = 0x4;
        private const uint ClsctxAll = 23;
        private const double SourceAmplitudeScale = 1.0 / 32768.0;
        private static readonly Guid AudioClientId = new Guid("1CB9AD4C-DBFA-4c32-B178-C2F568A703B2");
        private static readonly Guid RenderClientId = new Guid("F294ACFC-3146-4483-A7BF-ADDCA7C260E2");
        private static readonly Guid CaptureClientId = new Guid("C8ADBD64-E71E-48a0-A4DE-185C395CD317");
        private static readonly Guid AudioClockId = new Guid("CD63314F-3FBA-4a1b-812C-EF96358728E7");
        private static readonly CultureInfo I = CultureInfo.InvariantCulture;

        private readonly IMMDevice device;
        private readonly IAudioClient renderClient;
        private readonly IAudioClient captureClient;
        private readonly IAudioRenderClient renderer;
        private readonly IAudioCaptureClient capturer;
        private readonly IAudioClock renderClock;
        private readonly IAudioClock captureClock;
        private readonly WaveFormatEx mixFormat;
        private WaveFormatEx streamFormat;
        private readonly Dictionary<string, object> endpoint;
        private BinaryWriter captureWriter;
        private StreamWriter timestampWriter;
        private string capturePath;
        private long captureFrames;
        private long capturePackets;
        private long captureDiscontinuities;
        private long captureSilentPackets;
        private long captureTimestampErrors;
        private bool captureStarted;
        private bool renderStarted;
        private ulong qpcFrequency;

        [DllImport("kernel32.dll")]
        private static extern bool QueryPerformanceCounter(out long value);

        [DllImport("kernel32.dll")]
        private static extern bool QueryPerformanceFrequency(out long value);

        [DllImport("ole32.dll")]
        private static extern void CoTaskMemFree(IntPtr value);

        [DllImport("ole32.dll")]
        private static extern int PropVariantClear(ref PropVariant value);

        public Host(uint renderBufferHns, uint captureBufferHns)
        {
            long frequency;
            if (!QueryPerformanceFrequency(out frequency) || frequency <= 0)
                throw new InvalidOperationException("QueryPerformanceFrequency failed");
            qpcFrequency = (ulong)frequency;

            Type enumeratorType = Type.GetTypeFromCLSID(new Guid("BCDE0395-E52F-467C-8E3D-C4579291692E"));
            IMMDeviceEnumerator enumerator = (IMMDeviceEnumerator)Activator.CreateInstance(enumeratorType);
            Check(enumerator.GetDefaultAudioEndpoint(0, 0, out device), "IMMDeviceEnumerator.GetDefaultAudioEndpoint(eRender,eConsole)");
            endpoint = ReadEndpoint(device);
            renderClient = Activate<IAudioClient>(device, AudioClientId, "IMMDevice.Activate(render IAudioClient)");
            captureClient = Activate<IAudioClient>(device, AudioClientId, "IMMDevice.Activate(capture IAudioClient)");

            IntPtr mixPointer = IntPtr.Zero;
            try
            {
                Check(renderClient.GetMixFormat(out mixPointer), "IAudioClient.GetMixFormat(render)");
                mixFormat = Marshal.PtrToStructure(mixPointer, typeof(WaveFormatEx)) is WaveFormatEx
                    ? (WaveFormatEx)Marshal.PtrToStructure(mixPointer, typeof(WaveFormatEx))
                    : new WaveFormatEx();
                endpoint["mix_format"] = DescribeFormat(mixPointer, mixFormat);
            }
            finally
            {
                if (mixPointer != IntPtr.Zero)
                    CoTaskMemFree(mixPointer);
            }

            streamFormat = new WaveFormatEx
            {
                FormatTag = 3,
                Channels = mixFormat.Channels,
                SamplesPerSecond = mixFormat.SamplesPerSecond,
                BitsPerSample = 32,
                BlockAlign = (ushort)(mixFormat.Channels * 4),
                AverageBytesPerSecond = mixFormat.SamplesPerSecond * (uint)(mixFormat.Channels * 4),
                ExtraSize = 0
            };
            if (streamFormat.Channels == 0 || streamFormat.SamplesPerSecond == 0)
                throw new InvalidOperationException("The endpoint mix format has zero channels or sample rate");

            CheckFormat(renderClient, "IAudioClient.IsFormatSupported(shared render,float32)");
            CheckFormat(captureClient, "IAudioClient.IsFormatSupported(shared loopback,float32)");
            Check(renderClient.Initialize(Shared, 0, renderBufferHns, 0, ref streamFormat, IntPtr.Zero), "IAudioClient.Initialize(shared render)");
            Check(captureClient.Initialize(Shared, Loopback, captureBufferHns, 0, ref streamFormat, IntPtr.Zero), "IAudioClient.Initialize(shared loopback)");
            renderer = GetService<IAudioRenderClient>(renderClient, RenderClientId, "render IAudioRenderClient");
            capturer = GetService<IAudioCaptureClient>(captureClient, CaptureClientId, "capture IAudioCaptureClient");
            renderClock = GetService<IAudioClock>(renderClient, AudioClockId, "render IAudioClock");
            captureClock = GetService<IAudioClock>(captureClient, AudioClockId, "capture IAudioClock");
        }

        private static void Check(int hresult, string operation)
        {
            if (hresult < 0)
                throw new WasapiException(operation, hresult);
            if (hresult != 0 && operation.IndexOf("IsFormatSupported", StringComparison.Ordinal) >= 0)
                throw new WasapiException(operation + " returned a closest-match format", hresult);
        }

        private void CheckFormat(IAudioClient client, string operation)
        {
            IntPtr closest = IntPtr.Zero;
            try
            {
                Check(client.IsFormatSupported(Shared, ref streamFormat, out closest), operation);
            }
            finally
            {
                if (closest != IntPtr.Zero)
                    CoTaskMemFree(closest);
            }
        }

        private static T Activate<T>(IMMDevice source, Guid id, string operation) where T : class
        {
            object value;
            Check(source.Activate(ref id, ClsctxAll, IntPtr.Zero, out value), operation);
            return (T)value;
        }

        private static T GetService<T>(IAudioClient client, Guid id, string operation) where T : class
        {
            IntPtr pointer;
            Check(client.GetService(ref id, out pointer), "IAudioClient.GetService(" + operation + ")");
            try
            {
                return (T)Marshal.GetObjectForIUnknown(pointer);
            }
            finally
            {
                Marshal.Release(pointer);
            }
        }

        private static Dictionary<string, object> ReadEndpoint(IMMDevice source)
        {
            string id;
            uint state;
            Check(source.GetId(out id), "IMMDevice.GetId");
            Check(source.GetState(out state), "IMMDevice.GetState");
            IPropertyStore store;
            Check(source.OpenPropertyStore(0, out store), "IMMDevice.OpenPropertyStore");
            PropertyKey key = new PropertyKey
            {
                FormatId = new Guid("a45c254e-df1c-4efd-8020-67d146a850e0"),
                PropertyId = 14
            };
            PropVariant value = new PropVariant();
            string name = "";
            try
            {
                Check(store.GetValue(ref key, out value), "IPropertyStore.GetValue(PKEY_Device_FriendlyName)");
                if (value.VariantType == 31 && value.Value != IntPtr.Zero)
                    name = Marshal.PtrToStringUni(value.Value);
            }
            finally
            {
                PropVariantClear(ref value);
            }
            string stateName = state == 1 ? "ACTIVE" : state == 2 ? "DISABLED" : state == 4 ? "NOTPRESENT" : state == 8 ? "UNPLUGGED" : "UNKNOWN";
            return new Dictionary<string, object>
            {
                { "id", id },
                { "name", name },
                { "state", state },
                { "state_name", stateName },
                { "data_flow", "eRender" },
                { "role", "eConsole" }
            };
        }

        private static Dictionary<string, object> DescribeFormat(IntPtr pointer, WaveFormatEx format)
        {
            Dictionary<string, object> result = FormatDictionary(format);
            if (format.FormatTag == 0xFFFE && format.ExtraSize >= 22)
            {
                result["valid_bits_per_sample"] = (ushort)Marshal.ReadInt16(pointer, 18);
                result["channel_mask"] = (uint)Marshal.ReadInt32(pointer, 20);
                byte[] guidBytes = new byte[16];
                Marshal.Copy(IntPtr.Add(pointer, 24), guidBytes, 0, 16);
                result["sub_format"] = new Guid(guidBytes).ToString();
            }
            return result;
        }

        private static Dictionary<string, object> FormatDictionary(WaveFormatEx format)
        {
            return new Dictionary<string, object>
            {
                { "format_tag", format.FormatTag },
                { "format_tag_name", format.FormatTag == 3 ? "IEEE_FLOAT" : format.FormatTag == 1 ? "PCM" : format.FormatTag == 0xFFFE ? "EXTENSIBLE" : "OTHER" },
                { "channels", format.Channels },
                { "sample_rate", format.SamplesPerSecond },
                { "average_bytes_per_second", format.AverageBytesPerSecond },
                { "block_align", format.BlockAlign },
                { "bits_per_sample", format.BitsPerSample },
                { "extra_size", format.ExtraSize }
            };
        }

        private static long Qpc()
        {
            long value;
            if (!QueryPerformanceCounter(out value))
                throw new InvalidOperationException("QueryPerformanceCounter failed");
            return value;
        }

        public static Dictionary<string, object> Stamp()
        {
            DateTime utc = DateTime.UtcNow;
            return new Dictionary<string, object>
            {
                { "qpc", Qpc() },
                { "utc", utc.ToString("o", I) },
                { "utc_ticks", utc.Ticks }
            };
        }

        private static string F(double value)
        {
            return value.ToString("R", I);
        }

        private Dictionary<string, object> ClientInfo(IAudioClient client, string name)
        {
            uint buffer;
            long latency;
            long defaultPeriod;
            long minimumPeriod;
            Check(client.GetBufferSize(out buffer), name + ".GetBufferSize");
            Check(client.GetStreamLatency(out latency), name + ".GetStreamLatency");
            Check(client.GetDevicePeriod(out defaultPeriod, out minimumPeriod), name + ".GetDevicePeriod");
            return new Dictionary<string, object>
            {
                { "actual_buffer_frames", buffer },
                { "actual_buffer_s", (double)buffer / streamFormat.SamplesPerSecond },
                { "stream_latency_hns", latency },
                { "stream_latency_s", latency / 10000000.0 },
                { "default_period_hns", defaultPeriod },
                { "minimum_period_hns", minimumPeriod }
            };
        }

        public Dictionary<string, object> Configuration(uint requestedRenderBufferHns, uint requestedCaptureBufferHns)
        {
            return new Dictionary<string, object>
            {
                { "endpoint", endpoint },
                { "stream_format", FormatDictionary(streamFormat) },
                { "qpc_frequency", qpcFrequency },
                { "render", new Dictionary<string, object>(ClientInfo(renderClient, "render")) { { "requested_buffer_hns", requestedRenderBufferHns }, { "requested_buffer_frames", requestedRenderBufferHns / 10000000.0 * streamFormat.SamplesPerSecond } } },
                { "capture", new Dictionary<string, object>(ClientInfo(captureClient, "capture")) { { "requested_buffer_hns", requestedCaptureBufferHns }, { "requested_buffer_frames", requestedCaptureBufferHns / 10000000.0 * streamFormat.SamplesPerSecond }, { "loopback", true }, { "share_mode", "SHARED" } } }
            };
        }

        private static StreamWriter CreateTextWriter(string path)
        {
            return new StreamWriter(new FileStream(path, FileMode.CreateNew, FileAccess.Write, FileShare.Read), new UTF8Encoding(false));
        }

        public Dictionary<string, object> StartCapture(string wavPath, string timestampsPath)
        {
            if (captureStarted)
                throw new InvalidOperationException("Capture is already active");
            capturePath = wavPath;
            captureWriter = new BinaryWriter(new FileStream(wavPath, FileMode.CreateNew, FileAccess.Write, FileShare.Read), Encoding.ASCII, false);
            WriteWavHeader(captureWriter, 0);
            timestampWriter = CreateTextWriter(timestampsPath);
            timestampWriter.WriteLine("packet_index,capture_frame_start,frames,flags,device_position,qpc_position,host_qpc,utc_ticks");
            Check(captureClient.Start(), "capture IAudioClient.Start(loopback)");
            captureStarted = true;
            Dictionary<string, object> result = Stamp();
            result["capture_wav"] = wavPath;
            result["capture_timestamps_csv"] = timestampsPath;
            result["loopback_started"] = true;
            return result;
        }

        public void PumpCapture()
        {
            if (!captureStarted)
                return;
            while (true)
            {
                uint packetFrames;
                Check(capturer.GetNextPacketSize(out packetFrames), "IAudioCaptureClient.GetNextPacketSize");
                if (packetFrames == 0)
                    break;
                IntPtr data;
                uint flags;
                ulong devicePosition;
                ulong qpcPosition;
                Check(capturer.GetBuffer(out data, out packetFrames, out flags, out devicePosition, out qpcPosition), "IAudioCaptureClient.GetBuffer");
                try
                {
                    int byteCount = checked((int)(packetFrames * streamFormat.BlockAlign));
                    byte[] bytes = new byte[byteCount];
                    if ((flags & BufferSilent) == 0 && byteCount > 0)
                        Marshal.Copy(data, bytes, 0, byteCount);
                    captureWriter.Write(bytes);
                    DateTime utc = DateTime.UtcNow;
                    timestampWriter.WriteLine(string.Join(",", new[]
                    {
                        capturePackets.ToString(I), captureFrames.ToString(I), packetFrames.ToString(I), flags.ToString(I),
                        devicePosition.ToString(I), qpcPosition.ToString(I), Qpc().ToString(I), utc.Ticks.ToString(I)
                    }));
                    captureFrames += packetFrames;
                    capturePackets++;
                    if ((flags & BufferDataDiscontinuity) != 0)
                        captureDiscontinuities++;
                    if ((flags & BufferSilent) != 0)
                        captureSilentPackets++;
                    if ((flags & BufferTimestampError) != 0)
                        captureTimestampErrors++;
                }
                finally
                {
                    Check(capturer.ReleaseBuffer(packetFrames), "IAudioCaptureClient.ReleaseBuffer");
                }
            }
        }

        public Dictionary<string, object> StopCapture()
        {
            if (!captureStarted)
                return CaptureSummary();
            PumpCapture();
            Check(captureClient.Stop(), "capture IAudioClient.Stop(loopback)");
            captureStarted = false;
            timestampWriter.Flush();
            timestampWriter.Close();
            captureWriter.Flush();
            captureWriter.Seek(0, SeekOrigin.Begin);
            WriteWavHeader(captureWriter, captureFrames);
            captureWriter.Flush();
            captureWriter.Close();
            Dictionary<string, object> result = CaptureSummary();
            result.Add("stop", Stamp());
            return result;
        }

        private Dictionary<string, object> CaptureSummary()
        {
            return new Dictionary<string, object>
            {
                { "capture_wav", capturePath },
                { "capture_frames", captureFrames },
                { "capture_packets", capturePackets },
                { "capture_duration_s", (double)captureFrames / streamFormat.SamplesPerSecond },
                { "capture_discontinuities", captureDiscontinuities },
                { "capture_silent_packets", captureSilentPackets },
                { "capture_timestamp_errors", captureTimestampErrors },
                { "capture_channels", streamFormat.Channels },
                { "capture_sample_rate", streamFormat.SamplesPerSecond },
                { "capture_format", "float32" }
            };
        }

        private void WriteWavHeader(BinaryWriter writer, long frames)
        {
            uint dataBytes = checked((uint)(frames * streamFormat.BlockAlign));
            writer.BaseStream.Seek(0, SeekOrigin.Begin);
            writer.Write(Encoding.ASCII.GetBytes("RIFF"));
            writer.Write(50 + dataBytes);
            writer.Write(Encoding.ASCII.GetBytes("WAVE"));
            writer.Write(Encoding.ASCII.GetBytes("fmt "));
            writer.Write(18);
            writer.Write((ushort)3);
            writer.Write(streamFormat.Channels);
            writer.Write(streamFormat.SamplesPerSecond);
            writer.Write(streamFormat.AverageBytesPerSecond);
            writer.Write(streamFormat.BlockAlign);
            writer.Write(streamFormat.BitsPerSample);
            writer.Write((ushort)0);
            writer.Write(Encoding.ASCII.GetBytes("fact"));
            writer.Write(4);
            writer.Write(checked((uint)frames));
            writer.Write(Encoding.ASCII.GetBytes("data"));
            writer.Write(dataBytes);
            writer.Flush();
        }

        public Dictionary<string, object> Snapshot()
        {
            Dictionary<string, object> result = Stamp();
            result["capture_frames"] = captureFrames;
            result["capture_packets"] = capturePackets;
            result["capture_discontinuities"] = captureDiscontinuities;
            result["capture_silent_packets"] = captureSilentPackets;
            result["capture_timestamp_errors"] = captureTimestampErrors;
            uint padding;
            int paddingHr = captureClient.GetCurrentPadding(out padding);
            result["capture_padding_hresult"] = "0x" + unchecked((uint)paddingHr).ToString("X8");
            if (paddingHr >= 0)
                result["capture_padding_frames"] = padding;
            long latency;
            int latencyHr = captureClient.GetStreamLatency(out latency);
            result["capture_stream_latency_hresult"] = "0x" + unchecked((uint)latencyHr).ToString("X8");
            if (latencyHr >= 0)
                result["capture_stream_latency_hns"] = latency;
            ulong position;
            ulong clockQpc;
            int clockHr = captureClock.GetPosition(out position, out clockQpc);
            result["capture_clock_hresult"] = "0x" + unchecked((uint)clockHr).ToString("X8");
            if (clockHr >= 0)
            {
                result["capture_clock_position"] = position;
                result["capture_clock_qpc"] = clockQpc;
            }
            return result;
        }

        private sealed class SourceData
        {
            public float[] Samples;
            public int Frames;
            public int InputRate;
            public int InputChannels;
            public int InputFormat;
            public int OutputRate;
            public int OutputChannels;
            public double Duration;
        }

        private static SourceData LoadSource(string path, int outputRate, int outputChannels, double maximumDuration)
        {
            byte[] bytes = File.ReadAllBytes(path);
            if (bytes.Length < 44 || Encoding.ASCII.GetString(bytes, 0, 4) != "RIFF" || Encoding.ASCII.GetString(bytes, 8, 4) != "WAVE")
                throw new InvalidDataException("source.wav is not RIFF/WAVE");
            int format = 0;
            int channels = 0;
            int rate = 0;
            int bits = 0;
            int dataOffset = -1;
            int dataLength = 0;
            int offset = 12;
            while (offset + 8 <= bytes.Length)
            {
                string chunk = Encoding.ASCII.GetString(bytes, offset, 4);
                int length = BitConverter.ToInt32(bytes, offset + 4);
                int body = offset + 8;
                if (length < 0 || body > bytes.Length - length)
                    throw new InvalidDataException("Invalid WAV chunk length");
                if (chunk == "fmt ")
                {
                    if (length < 16)
                        throw new InvalidDataException("Short WAV fmt chunk");
                    format = BitConverter.ToUInt16(bytes, body);
                    channels = BitConverter.ToUInt16(bytes, body + 2);
                    rate = checked((int)BitConverter.ToUInt32(bytes, body + 4));
                    bits = BitConverter.ToUInt16(bytes, body + 14);
                    if (format == 0xFFFE && length >= 40)
                        format = BitConverter.ToUInt16(bytes, body + 24);
                }
                else if (chunk == "data")
                {
                    dataOffset = body;
                    dataLength = length;
                }
                offset = body + length + (length & 1);
            }
            if (dataOffset < 0 || channels <= 0 || rate <= 0)
                throw new InvalidDataException("WAV data or format is missing");
            if (!((format == 1 && bits == 16) || (format == 3 && bits == 32)))
                throw new InvalidDataException("Only PCM16 and float32 source WAV are supported; actual format=" + format + ", bits=" + bits);
            int bytesPerSample = bits / 8;
            int align = channels * bytesPerSample;
            int availableFrames = dataLength / align;
            int wantedFrames = availableFrames;
            if (maximumDuration > 0)
                wantedFrames = Math.Min(wantedFrames, checked((int)Math.Ceiling(maximumDuration * rate)) + 1);
            float[] mono = new float[wantedFrames];
            for (int frame = 0; frame < wantedFrames; frame++)
            {
                double sample = 0;
                for (int channel = 0; channel < channels; channel++)
                {
                    int at = dataOffset + frame * align + channel * bytesPerSample;
                    sample += format == 1 ? BitConverter.ToInt16(bytes, at) * SourceAmplitudeScale : BitConverter.ToSingle(bytes, at);
                }
                mono[frame] = (float)(sample / channels);
            }
            int outputFrames = Math.Max(1, checked((int)Math.Round((double)wantedFrames * outputRate / rate)));
            float[] resampled = new float[outputFrames];
            for (int frame = 0; frame < outputFrames; frame++)
            {
                double position = (double)frame * rate / outputRate;
                int first = Math.Min((int)position, wantedFrames - 1);
                int second = Math.Min(first + 1, wantedFrames - 1);
                double fraction = position - first;
                resampled[frame] = (float)(mono[first] * (1.0 - fraction) + mono[second] * fraction);
            }
            float[] interleaved = new float[checked(outputFrames * outputChannels)];
            for (int frame = 0; frame < outputFrames; frame++)
                for (int channel = 0; channel < outputChannels; channel++)
                    interleaved[frame * outputChannels + channel] = resampled[frame];
            return new SourceData
            {
                Samples = interleaved,
                Frames = outputFrames,
                InputRate = rate,
                InputChannels = channels,
                InputFormat = format,
                OutputRate = outputRate,
                OutputChannels = outputChannels,
                Duration = (double)outputFrames / outputRate
            };
        }

        public Dictionary<string, object> RunDirect(string sourcePath, string workDir, string variant, double durationSec, double drainTimeoutSec)
        {
            if (durationSec <= 0)
                throw new ArgumentOutOfRangeException("durationSec");
            SourceData source = LoadSource(sourcePath, (int)streamFormat.SamplesPerSecond, streamFormat.Channels, durationSec + 1.0);
            string wavPath = Path.Combine(workDir, variant + "_capture.wav");
            string timestampsPath = Path.Combine(workDir, variant + "_capture_timestamps.csv");
            string telemetryPath = Path.Combine(workDir, variant + "_telemetry.csv");
            string feedPath = Path.Combine(workDir, variant + "_feed.csv");
            string markersPath = Path.Combine(workDir, variant + "_send_markers.csv");
            Dictionary<string, object> captureStart = StartCapture(wavPath, timestampsPath);
            using (StreamWriter telemetry = CreateTextWriter(telemetryPath))
            using (StreamWriter feed = CreateTextWriter(feedPath))
            using (StreamWriter markers = CreateTextWriter(markersPath))
            {
                telemetry.WriteLine("elapsed_s,host_qpc,utc_ticks,render_padding_frames,render_free_frames,render_buffer_frames,render_stream_latency_hns,render_clock_position,render_clock_qpc,capture_frames,capture_packets,capture_discontinuities");
                feed.WriteLine("sequence,host_qpc,utc_ticks,source_frame_start,frames,render_frame_start");
                markers.WriteLine("marker_index,host_qpc,utc_ticks,render_frame_start,source_frame_start");
                try
                {
                    long preRollEnd = Qpc() + (long)(qpcFrequency / 10);
                    while (Qpc() < preRollEnd)
                    {
                        PumpCapture();
                        Thread.Sleep(2);
                    }
                    Check(renderClient.Start(), "render IAudioClient.Start(shared)");
                    renderStarted = true;
                    long renderStartQpc = Qpc();
                    DateTime renderStartUtc = DateTime.UtcNow;
                    uint renderBuffer;
                    Check(renderClient.GetBufferSize(out renderBuffer), "render.GetBufferSize");
                    long renderFrames = 0;
                    long markerIndex = 0;
                    long feedSequence = 0;
                    int sourceFrame = 0;
                    long nextTelemetry = renderStartQpc;
                    bool drainTimedOut = false;
                    long drainDeadline = renderStartQpc + (long)((durationSec + drainTimeoutSec) * qpcFrequency);
                    while (true)
                    {
                        PumpCapture();
                        long now = Qpc();
                        double elapsed = (now - renderStartQpc) / (double)qpcFrequency;
                        uint padding;
                        Check(renderClient.GetCurrentPadding(out padding), "render.GetCurrentPadding");
                        uint freeFrames = padding >= renderBuffer ? 0 : renderBuffer - padding;
                        if (elapsed < durationSec)
                        {
                            if (freeFrames > 0)
                            {
                                int frames = (int)Math.Min(freeFrames, source.Frames - sourceFrame);
                                if (sourceFrame == 0)
                                {
                                    DateTime markerUtc = DateTime.UtcNow;
                                    markers.WriteLine(string.Join(",", new[] { markerIndex.ToString(I), now.ToString(I), markerUtc.Ticks.ToString(I), renderFrames.ToString(I), "0" }));
                                }
                                IntPtr buffer;
                                Check(renderer.GetBuffer((uint)frames, out buffer), "IAudioRenderClient.GetBuffer");
                                Marshal.Copy(source.Samples, sourceFrame * streamFormat.Channels, buffer, frames * streamFormat.Channels);
                                Check(renderer.ReleaseBuffer((uint)frames, 0), "IAudioRenderClient.ReleaseBuffer");
                                DateTime feedUtc = DateTime.UtcNow;
                                feed.WriteLine(string.Join(",", new[] { feedSequence.ToString(I), now.ToString(I), feedUtc.Ticks.ToString(I), sourceFrame.ToString(I), frames.ToString(I), renderFrames.ToString(I) }));
                                feedSequence++;
                                sourceFrame += frames;
                                renderFrames += frames;
                                if (sourceFrame == source.Frames)
                                {
                                    sourceFrame = 0;
                                    markerIndex++;
                                }
                            }
                            else
                            {
                                Thread.Sleep(1);
                            }
                        }
                        else
                        {
                            if (padding == 0)
                                break;
                            if (now >= drainDeadline)
                            {
                                drainTimedOut = true;
                                break;
                            }
                            Thread.Sleep(2);
                        }
                        if (now >= nextTelemetry)
                        {
                            long latency;
                            Check(renderClient.GetStreamLatency(out latency), "render.GetStreamLatency");
                            ulong position;
                            ulong clockQpc;
                            Check(renderClock.GetPosition(out position, out clockQpc), "render IAudioClock.GetPosition");
                            DateTime telemetryUtc = DateTime.UtcNow;
                            telemetry.WriteLine(string.Join(",", new[]
                            {
                                F(elapsed), now.ToString(I), telemetryUtc.Ticks.ToString(I), padding.ToString(I), freeFrames.ToString(I),
                                renderBuffer.ToString(I), latency.ToString(I), position.ToString(I), clockQpc.ToString(I),
                                captureFrames.ToString(I), capturePackets.ToString(I), captureDiscontinuities.ToString(I)
                            }));
                            nextTelemetry = now + (long)qpcFrequency;
                        }
                    }
                    Check(renderClient.Stop(), "render IAudioClient.Stop(shared)");
                    renderStarted = false;
                    Dictionary<string, object> renderStop = Stamp();
                    long captureTailDeadline = Qpc() + (long)(qpcFrequency / 4);
                    while (Qpc() < captureTailDeadline)
                    {
                        PumpCapture();
                        Thread.Sleep(2);
                    }
                    Dictionary<string, object> captureStop = StopCapture();
                    return new Dictionary<string, object>
                    {
                        { "variant", variant },
                        { "capture_start", captureStart },
                        { "render_start", new Dictionary<string, object> { { "qpc", renderStartQpc }, { "utc_ticks", renderStartUtc.Ticks }, { "utc", renderStartUtc.ToString("o", I) } } },
                        { "render_stop", renderStop },
                        { "capture_stop", captureStop },
                        { "requested_duration_s", durationSec },
                        { "render_frames_submitted", renderFrames },
                        { "render_audio_duration_s", (double)renderFrames / streamFormat.SamplesPerSecond },
                        { "render_feed_calls", feedSequence },
                        { "send_markers_csv", markersPath },
                        { "feed_csv", feedPath },
                        { "telemetry_csv", telemetryPath },
                        { "drain_timed_out", drainTimedOut },
                        { "source_wav", sourcePath },
                        { "source_duration_s", source.Duration },
                        { "source_input_rate", source.InputRate },
                        { "source_input_channels", source.InputChannels },
                        { "source_input_format", source.InputFormat == 1 ? "PCM16" : "float32" },
                        { "conversion", "RIFF decode; channel average to mono; int16/32768 or float32; linear interpolation to endpoint rate; mono replicated to all endpoint channels" }
                    };
                }
                finally
                {
                    if (renderStarted)
                    {
                        renderClient.Stop();
                        renderStarted = false;
                    }
                    if (captureStarted)
                        StopCapture();
                }
            }
        }

        public void Dispose()
        {
            if (renderStarted)
            {
                renderClient.Stop();
                renderStarted = false;
            }
            if (captureStarted)
                StopCapture();
            if (timestampWriter != null)
                timestampWriter.Dispose();
            if (captureWriter != null)
                captureWriter.Dispose();
        }
    }
}
"@

if (-not ("SkullWasapi.Host" -as [type])) {
    Add-Type -TypeDefinition $nativeSource -Language CSharp
}

function Show-Usage {
    @"
T-066 native Windows WASAPI harness (PowerShell 5.1, inline C#, system COM only).

Compile check:
  powershell -NoProfile -ExecutionPolicy Bypass -File .\research\bench\wasapi_loopback.ps1 -Help

Read endpoint and negotiate shared render/loopback without playing audio:
  powershell -NoProfile -ExecutionPolicy Bypass -File .\research\bench\wasapi_loopback.ps1 -Mode Probe

Direct bounded-queue render; source_ready.json and services_ready.json are mandatory:
  powershell -NoProfile -ExecutionPolicy Bypass -File .\research\bench\wasapi_loopback.ps1 -Mode Direct -Variant direct_smoke -DurationSec 10
  powershell -NoProfile -ExecutionPolicy Bypass -File .\research\bench\wasapi_loopback.ps1 -Mode Direct -Variant direct -DurationSec 600

Independent host loopback for a WSL request:
  powershell -NoProfile -ExecutionPolicy Bypass -File .\research\bench\wasapi_loopback.ps1 -Mode Capture -Variant wsl_smoke
  powershell -NoProfile -ExecutionPolicy Bypass -File .\research\bench\wasapi_loopback.ps1 -Mode Capture -Variant wsl_none
  powershell -NoProfile -ExecutionPolicy Bypass -File .\research\bench\wasapi_loopback.ps1 -Mode Capture -Variant wsl_50ms

WorkDir defaults to `$env:TEMP\skull-wasapi. WAV, CSV telemetry and handshakes stay there.
The script does not change endpoints, pairing, mute, services or audio modes.
"@
}

function Write-JsonAtomic {
    param([string]$Path, [object]$Data, [int]$Depth = 12)
    $json = $Data | ConvertTo-Json -Depth $Depth
    $temporary = "$Path.tmp.$PID.$([Guid]::NewGuid().ToString('N'))"
    try {
        [System.IO.File]::WriteAllText($temporary, $json + [Environment]::NewLine, (New-Object System.Text.UTF8Encoding($false)))
        [System.IO.File]::Move($temporary, $Path)
    }
    finally {
        if (Test-Path -LiteralPath $temporary) {
            Remove-Item -LiteralPath $temporary -Force
        }
    }
}

function Read-JsonFile {
    param([string]$Path)
    $lastError = $null
    for ($attempt = 0; $attempt -lt 5; $attempt++) {
        try {
            return [System.IO.File]::ReadAllText($Path) | ConvertFrom-Json
        }
        catch {
            $lastError = $_.Exception
            Start-Sleep -Milliseconds 100
        }
    }
    throw $lastError
}

function Convert-ToWindowsPath {
    param([string]$Path)
    if ($Path -match '^/mnt/([a-zA-Z])/(.*)$') {
        return (($matches[1].ToUpper() + ":\" + ($matches[2] -replace '/', '\')))
    }
    return $Path
}

function Wait-File {
    param([string]$Path, [double]$TimeoutSec, [string]$Description)
    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSec)
    while (-not (Test-Path -LiteralPath $Path)) {
        if ([DateTime]::UtcNow -ge $deadline) {
            throw "Timed out waiting for $Description at $Path"
        }
        Start-Sleep -Milliseconds 250
    }
    return (Get-Item -LiteralPath $Path)
}

function Get-Field {
    param([object]$Object, [string[]]$Names)
    foreach ($name in $Names) {
        $parts = $name.Split('.')
        $value = $Object
        $found = $true
        foreach ($part in $parts) {
            if ($null -eq $value -or $null -eq ($value.PSObject.Properties[$part])) {
                $found = $false
                break
            }
            $value = $value.$part
        }
        if ($found -and $null -ne $value -and "$value" -ne "") {
            return $value
        }
    }
    return $null
}

function Get-CompletedResultPath {
    param([string]$Mode, [string]$Variant, [string]$Directory)
    if ($Mode -eq "Direct") {
        return Join-Path $Directory $(if ($Variant -eq "direct") { "host_direct_done.json" } else { "direct_smoke_done.json" })
    }
    if ($Mode -eq "Capture" -or $Mode -eq "GuardSelfTest") {
        return Join-Path $Directory "capture_ok_$Variant.json"
    }
    return $null
}

function Test-CompletedResult {
    param([string]$Path, [string]$Variant)
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return $false
    }
    try {
        $result = Read-JsonFile $Path
        $status = Get-Field $result @("status")
        $resultVariant = Get-Field $result @("variant")
        $frames = Get-Field $result @("capture_stop.capture_frames")
        $markers = Get-Field $result @("marker_analysis.count")
        $missing = Get-Field $result @("marker_analysis.missing_count")
        $duplicates = Get-Field $result @("marker_analysis.duplicate_count")
        $wav = Get-Field $result @("capture_stop.capture_wav", "capture_start.capture_wav")
        if ($wav) {
            $wav = Convert-ToWindowsPath ([string]$wav)
            if (-not [System.IO.Path]::IsPathRooted($wav)) {
                $wav = Join-Path (Split-Path -Parent $Path) $wav
            }
        }
        return $status -eq "done" -and $resultVariant -eq $Variant -and $frames -gt 0 -and $markers -gt 0 -and $missing -eq 0 -and $duplicates -eq 0 -and $wav -and (Test-Path -LiteralPath $wav -PathType Leaf) -and (Get-Item -LiteralPath $wav).Length -gt 44
    }
    catch {
        return $false
    }
}

function Enter-CaptureLock {
    param([string]$Directory, [string]$Variant)
    $lockPath = Join-Path $Directory "capture_$Variant.lock"
    try {
        $stream = [System.IO.File]::Open($lockPath, [System.IO.FileMode]::OpenOrCreate, [System.IO.FileAccess]::ReadWrite, [System.IO.FileShare]::None)
    }
    catch [System.IO.IOException] {
        $conflict = [ordered]@{
            status = "conflict"
            error = "duplicate_capture"
            variant = $Variant
            work_dir = $Directory
            lock_path = $lockPath
            pid = $PID
        }
        [Console]::Out.WriteLine(($conflict | ConvertTo-Json -Depth 4 -Compress))
        exit 4
    }
    try {
        $stream.SetLength(0)
        $owner = [ordered]@{
            status = "owned"
            variant = $Variant
            work_dir = $Directory
            pid = $PID
            process_start = [System.Diagnostics.Process]::GetCurrentProcess().StartTime.ToUniversalTime().ToString("o")
            acquired = [SkullWasapi.Host]::Stamp()
        }
        $bytes = (New-Object System.Text.UTF8Encoding($false)).GetBytes(($owner | ConvertTo-Json -Depth 6))
        $stream.Write($bytes, 0, $bytes.Length)
        $stream.Flush()
        return $stream
    }
    catch {
        $stream.Dispose()
        throw
    }
}

function Assert-NewArtifacts {
    param([string[]]$Paths)
    foreach ($path in $Paths) {
        if (Test-Path -LiteralPath $path) {
            throw "artifact_exists: $path; retries require a new variant or run directory"
        }
    }
}

function Test-PlaybackFileFresh {
    param(
        [string]$Path,
        [string]$Variant,
        [string]$RunId,
        [datetime]$RequestWriteTimeUtc,
        [datetime]$ReadyWriteTimeUtc,
        [string]$Stage
    )
    if (-not (Test-Path -LiteralPath $Path -PathType Leaf)) {
        return $false
    }
    $item = Get-Item -LiteralPath $Path
    if ($item.LastWriteTimeUtc -lt $RequestWriteTimeUtc -or $item.LastWriteTimeUtc -lt $ReadyWriteTimeUtc) {
        return $false
    }
    $document = Read-JsonFile $Path
    $actualVariant = Get-Field $document @("variant", "name")
    if ([string]$actualVariant -ne $Variant) {
        throw "playback_variant_mismatch for ${Stage}: expected $Variant, actual $actualVariant"
    }
    if ($RunId) {
        $actualRunId = Get-Field $document @("run_id")
        if (-not $actualRunId -or [string]$actualRunId -ne $RunId) {
            throw "playback_run_id_mismatch for ${Stage}: expected $RunId, actual $actualRunId"
        }
    }
    if ($Stage -eq "done") {
        $playbackError = Get-Field $document @("error")
        if ($playbackError) {
            throw "WSL playback failed: $playbackError"
        }
        $completed = Get-Field $document @("completed")
        if ($null -ne $completed -and -not [bool]$completed) {
            throw "WSL playback reported completed=false"
        }
    }
    return $true
}

function Write-GuardSelfTestWav {
    param([string]$Path)
    $stream = [System.IO.File]::Open($Path, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
    $writer = New-Object System.IO.BinaryWriter($stream)
    try {
        $writer.Write([System.Text.Encoding]::ASCII.GetBytes("RIFF"))
        $writer.Write([uint32]38)
        $writer.Write([System.Text.Encoding]::ASCII.GetBytes("WAVE"))
        $writer.Write([System.Text.Encoding]::ASCII.GetBytes("fmt "))
        $writer.Write([uint32]16)
        $writer.Write([uint16]1)
        $writer.Write([uint16]1)
        $writer.Write([uint32]8000)
        $writer.Write([uint32]16000)
        $writer.Write([uint16]2)
        $writer.Write([uint16]16)
        $writer.Write([System.Text.Encoding]::ASCII.GetBytes("data"))
        $writer.Write([uint32]2)
        $writer.Write([uint16]0)
    }
    finally {
        $writer.Dispose()
    }
}

function Get-WavHashes {
    param([string]$Path)
    $bytes = [System.IO.File]::ReadAllBytes($Path)
    if ($bytes.Length -lt 44 -or [System.Text.Encoding]::ASCII.GetString($bytes, 0, 4) -ne "RIFF" -or [System.Text.Encoding]::ASCII.GetString($bytes, 8, 4) -ne "WAVE") {
        throw "source is not RIFF/WAVE: $Path"
    }
    $offset = 12
    $dataOffset = -1
    $dataLength = 0
    while ($offset + 8 -le $bytes.Length) {
        $kind = [System.Text.Encoding]::ASCII.GetString($bytes, $offset, 4)
        $length = [System.BitConverter]::ToUInt32($bytes, $offset + 4)
        $body = $offset + 8
        if ($body + $length -gt $bytes.Length) {
            throw "Invalid WAV chunk length in $Path"
        }
        if ($kind -eq "data") {
            $dataOffset = $body
            $dataLength = $length
            break
        }
        $offset = $body + $length + ($length % 2)
    }
    if ($dataOffset -lt 0) {
        throw "WAV data chunk is missing: $Path"
    }
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $fileHash = [System.BitConverter]::ToString($sha.ComputeHash($bytes)).Replace("-", "").ToLowerInvariant()
        $pcmHash = [System.BitConverter]::ToString($sha.ComputeHash($bytes, [int]$dataOffset, [int]$dataLength)).Replace("-", "").ToLowerInvariant()
    }
    finally {
        $sha.Dispose()
    }
    return @{ FileHash = $fileHash; PcmHash = $pcmHash }
}

function Wait-Readiness {
    param([string]$Directory, [double]$TimeoutSec, [string]$RequiredCaptureState = "inactive")
    $sourceReadyPath = Join-Path $Directory "source_ready.json"
    $servicesReadyPath = Join-Path $Directory "services_ready.json"
    Wait-File -Path $sourceReadyPath -TimeoutSec $TimeoutSec -Description "source_ready.json" | Out-Null
    $deadline = [DateTime]::UtcNow.AddSeconds($TimeoutSec)
    while ($true) {
        $remaining = ($deadline - [DateTime]::UtcNow).TotalSeconds
        if ($remaining -le 0) {
            throw "Timed out waiting for skull-capture=$RequiredCaptureState and skull-tts=inactive in services_ready.json"
        }
        Wait-File -Path $servicesReadyPath -TimeoutSec $remaining -Description "services_ready.json" | Out-Null
        $servicesReady = Read-JsonFile $servicesReadyPath
        $restoredPath = Join-Path $Directory "services_restored.json"
        $restoredIsNewer = (Test-Path -LiteralPath $restoredPath) -and ((Get-Item -LiteralPath $restoredPath).LastWriteTimeUtc -gt (Get-Item -LiteralPath $servicesReadyPath).LastWriteTimeUtc)
        $captureState = Get-Field $servicesReady @("current.skull-capture.ActiveState")
        $ttsState = Get-Field $servicesReady @("current.skull-tts.ActiveState")
        if (-not $restoredIsNewer -and $captureState -eq $RequiredCaptureState -and $ttsState -eq "inactive") {
            break
        }
        Start-Sleep -Milliseconds 500
    }
    $sourceReady = Read-JsonFile $sourceReadyPath
    foreach ($entry in @(@($sourceReady, "source"), @($servicesReady, "services"))) {
        $ready = Get-Field $entry[0] @("ready")
        if ($null -ne $ready -and -not [bool]$ready) {
            throw "$($entry[1]) readiness file explicitly reports ready=false"
        }
    }
    $sourcePath = Get-Field $sourceReady @("source_wav", "wav_path", "path", "source.path", "source.wav", "pcm.unit.path")
    if (-not $sourcePath) {
        $sourcePath = Join-Path $Directory "source.wav"
    }
    $sourcePath = Convert-ToWindowsPath ([string]$sourcePath)
    if (-not [System.IO.Path]::IsPathRooted($sourcePath)) {
        $sourcePath = Join-Path $Directory $sourcePath
    }
    if (-not (Test-Path -LiteralPath $sourcePath)) {
        throw "source WAV is missing: $sourcePath"
    }
    $expectedPcmHash = Get-Field $sourceReady @("pcm_sha256", "source.pcm_sha256", "pcm.unit.pcm_sha256")
    $expectedWavHash = Get-Field $sourceReady @("sha256", "source_wav_sha256", "wav_sha256", "source.sha256")
    if (-not $expectedPcmHash -and -not $expectedWavHash) {
        throw "source_ready.json has no recognized PCM/WAV SHA256 field"
    }
    $hashes = Get-WavHashes -Path $sourcePath
    if ($expectedPcmHash -and $hashes.PcmHash -ne ([string]$expectedPcmHash).ToLowerInvariant()) {
        throw "source PCM SHA256 mismatch: expected $expectedPcmHash, actual $($hashes.PcmHash)"
    }
    if ($expectedWavHash -and $hashes.FileHash -ne ([string]$expectedWavHash).ToLowerInvariant()) {
        throw "source WAV SHA256 mismatch: expected $expectedWavHash, actual $($hashes.FileHash)"
    }
    return @{
        SourceReady = $sourceReady
        ServicesReady = $servicesReady
        SourcePath = $sourcePath
        SourceHash = if ($expectedPcmHash) { $hashes.PcmHash } else { $hashes.FileHash }
        SourceFileHash = $hashes.FileHash
        SourceReadyPath = $sourceReadyPath
        ServicesReadyPath = $servicesReadyPath
    }
}

function Write-Failure {
    param([string]$Directory, [string]$Name, [System.Management.Automation.ErrorRecord]$ErrorRecord)
    $exception = $ErrorRecord.Exception
    $wasapi = $exception
    while ($null -ne $wasapi -and $wasapi -isnot [SkullWasapi.WasapiException]) {
        $wasapi = $wasapi.InnerException
    }
    $failure = [ordered]@{
        status = "failed"
        variant = $Name
        timestamp = [SkullWasapi.Host]::Stamp()
        message = $exception.Message
        error_type = $exception.GetType().FullName
        exception_details = $exception.ToString()
        script_stack_trace = $ErrorRecord.ScriptStackTrace
    }
    if ($null -ne $wasapi) {
        $unsignedHResult = [System.BitConverter]::ToUInt32([System.BitConverter]::GetBytes([int]$wasapi.WasapiHResult), 0)
        $failure.operation = $wasapi.Operation
        $failure.hresult = "0x{0:X8}" -f $unsignedHResult
        $failure.hresult_signed = $wasapi.WasapiHResult
    }
    foreach ($path in @((Join-Path $Directory "failed_$Name.json"), (Join-Path $Directory "failed.json"))) {
        if (-not (Test-Path -LiteralPath $path)) {
            Write-JsonAtomic -Path $path -Data $failure
        }
    }
}

function Invoke-Analysis {
    param([string]$RunPath, [string]$OutputPath)
    $metrics = Join-Path $PSScriptRoot "wasapi_metrics.py"
    & $PythonPath $metrics analyze --run $RunPath --output $OutputPath
    if ($LASTEXITCODE -ne 0) {
        throw "Offline marker analysis failed with exit code $LASTEXITCODE; see $OutputPath and failed_$Variant.json"
    }
}

if ($Help -or $Mode -eq "Help") {
    Show-Usage
    exit 0
}

New-Item -ItemType Directory -Path $WorkDir -Force | Out-Null
$WorkDir = (Resolve-Path -LiteralPath $WorkDir).Path
$completedResultPath = Get-CompletedResultPath -Mode $Mode -Variant $Variant -Directory $WorkDir
if ($completedResultPath -and (Test-CompletedResult -Path $completedResultPath -Variant $Variant)) {
    Get-Content -LiteralPath $completedResultPath -Raw
    exit 0
}
$session = $null
$captureLock = $null
$requestedRenderBufferHns = [uint32]1000000
$requestedCaptureBufferHns = [uint32]2000000
try {
    if ($Mode -in @("Direct", "Capture", "GuardSelfTest")) {
        if ($Mode -eq "Direct" -and $Variant -notin @("direct_smoke", "direct")) {
            throw "Direct mode requires direct_smoke or direct variant"
        }
        if ($Mode -eq "Capture" -and $Variant -notin @("wsl_smoke", "wsl_none", "wsl_50ms")) {
            throw "Capture mode requires wsl_smoke, wsl_none or wsl_50ms"
        }
        $captureLock = Enter-CaptureLock -Directory $WorkDir -Variant $Variant
    }

    if ($Mode -eq "GuardSelfTest") {
        $capturePath = Join-Path $WorkDir "${Variant}_capture.wav"
        $runPath = Join-Path $WorkDir "${Variant}_run.json"
        $readySignal = Join-Path $WorkDir "guard_selftest_ready.json"
        Assert-NewArtifacts -Paths @($capturePath, $runPath, $readySignal, $completedResultPath)
        Write-GuardSelfTestWav -Path $capturePath
        $run = [ordered]@{ status = "capturing"; variant = $Variant; capture_wav = $capturePath; owner_pid = $PID }
        Write-JsonAtomic -Path $runPath -Data $run
        Write-JsonAtomic -Path $readySignal -Data ([ordered]@{ status = "ready"; variant = $Variant; owner_pid = $PID; run_json = $runPath; capture_wav = $capturePath })
        Start-Sleep -Milliseconds ([Math]::Max(1, [int]($DurationSec * 1000)))
        $result = [ordered]@{
            status = "done"
            variant = $Variant
            source_sha256 = "guard-selftest"
            capture_start = @{ capture_wav = $capturePath }
            capture_stop = @{ capture_wav = $capturePath; capture_frames = 1; capture_packets = 1; capture_duration_s = 0.000125; capture_discontinuities = 0; capture_timestamp_errors = 0 }
            marker_analysis = @{ count = 1; expected_count = 1; missing_count = 0; duplicate_count = 0 }
            analysis_origin = "GuardSelfTest without audio hardware"
            windows_mix_only = $true
            audibility_or_bluetooth_link_claimed = $false
        }
        Write-JsonAtomic -Path $completedResultPath -Data $result
        $result | ConvertTo-Json -Depth 8
        exit 0
    }

    if ($Mode -eq "Direct") {
        $doneName = if ($Variant -eq "direct") { "host_direct_done.json" } else { "direct_smoke_done.json" }
        Assert-NewArtifacts -Paths @(
            (Join-Path $WorkDir "${Variant}_capture.wav"),
            (Join-Path $WorkDir "${Variant}_capture_timestamps.csv"),
            (Join-Path $WorkDir "${Variant}_telemetry.csv"),
            (Join-Path $WorkDir "${Variant}_feed.csv"),
            (Join-Path $WorkDir "${Variant}_send_markers.csv"),
            (Join-Path $WorkDir "${Variant}_run.json"),
            $completedResultPath,
            (Join-Path $WorkDir "failed_$Variant.json")
        )
    }

    if ($Mode -eq "Capture") {
        $capturePath = Join-Path $WorkDir "${Variant}_capture.wav"
        $timestampsPath = Join-Path $WorkDir "${Variant}_capture_timestamps.csv"
        $telemetryPath = Join-Path $WorkDir "${Variant}_telemetry.jsonl"
        $hostReadyPath = Join-Path $WorkDir "host_ready_$Variant.json"
        $runPath = Join-Path $WorkDir "${Variant}_run.json"
        Assert-NewArtifacts -Paths @($capturePath, $timestampsPath, $telemetryPath, $hostReadyPath, $runPath, $completedResultPath, (Join-Path $WorkDir "failed_$Variant.json"))
    }

    if ($Mode -eq "Probe") {
        $session = [SkullWasapi.Host]::new($requestedRenderBufferHns, $requestedCaptureBufferHns)
        $probe = [ordered]@{
            status = "ok"
            mode = "probe"
            timestamp = [SkullWasapi.Host]::Stamp()
            configuration = $session.Configuration($requestedRenderBufferHns, $requestedCaptureBufferHns)
            playback_performed = $false
        }
        $probePath = Join-Path $WorkDir "probe.json"
        Write-JsonAtomic -Path $probePath -Data $probe
        $probe | ConvertTo-Json -Depth 12
        exit 0
    }

    $ready = Wait-Readiness -Directory $WorkDir -TimeoutSec $ReadyTimeoutSec -RequiredCaptureState $CaptureServiceState
    $session = [SkullWasapi.Host]::new($requestedRenderBufferHns, $requestedCaptureBufferHns)
    $configuration = $session.Configuration($requestedRenderBufferHns, $requestedCaptureBufferHns)

    if ($Mode -eq "Direct") {
        if ($Variant -notin @("direct_smoke", "direct")) {
            throw "Direct mode requires direct_smoke or direct variant"
        }
        $run = $session.RunDirect($ready.SourcePath, $WorkDir, $Variant, $DurationSec, $DrainTimeoutSec)
        $run["status"] = "capture_complete"
        $run["source_sha256"] = $ready.SourceHash
        $run["source_wav_sha256"] = $ready.SourceFileHash
        $run["source_ready_json"] = $ready.SourceReadyPath
        $run["services_ready_json"] = $ready.ServicesReadyPath
        $run["configuration"] = $configuration
        $run["requested_buffer_hns"] = $requestedRenderBufferHns
        $run["powershell_version"] = $PSVersionTable.PSVersion.ToString()
        $run["invocation"] = [Environment]::CommandLine
        $runPath = Join-Path $WorkDir "${Variant}_run.json"
        Write-JsonAtomic -Path $runPath -Data $run
        $doneName = if ($Variant -eq "direct") { "host_direct_done.json" } else { "direct_smoke_done.json" }
        Invoke-Analysis -RunPath $runPath -OutputPath (Join-Path $WorkDir $doneName)
        Get-Content -LiteralPath (Join-Path $WorkDir $doneName) -Raw
        exit 0
    }

    if ($Mode -eq "Capture") {
        if ($Variant -notin @("wsl_smoke", "wsl_none", "wsl_50ms")) {
            throw "Capture mode requires wsl_smoke, wsl_none or wsl_50ms"
        }
        $requestPath = Join-Path $WorkDir "request_$Variant.json"
        $requestItem = Wait-File -Path $requestPath -TimeoutSec $RequestTimeoutSec -Description "request_$Variant.json"
        $requestWriteTimeUtc = $requestItem.LastWriteTimeUtc
        $request = Read-JsonFile $requestPath
        $requestRunId = Get-Field $request @("run_id")
        $requestVariant = Get-Field $request @("variant", "name")
        if ([string]$requestVariant -ne $Variant) {
            throw "Request variant mismatch: expected $Variant, actual $requestVariant"
        }
        $requestHash = Get-Field $request @("source_sha256", "sha256", "wav_sha256", "pcm_sha256", "source.sha256")
        if (-not $requestHash -or ([string]$requestHash).ToLowerInvariant() -ne $ready.SourceHash) {
            throw "Request source SHA256 mismatch: expected $($ready.SourceHash), actual $requestHash"
        }
        $capturePath = Join-Path $WorkDir "${Variant}_capture.wav"
        $timestampsPath = Join-Path $WorkDir "${Variant}_capture_timestamps.csv"
        $captureStart = $session.StartCapture($capturePath, $timestampsPath)
        $hostReady = [ordered]@{
            status = "ready"
            variant = $Variant
            timestamp = [SkullWasapi.Host]::Stamp()
            capture_start = $captureStart
            source_sha256 = $ready.SourceHash
            source_wav_sha256 = $ready.SourceFileHash
            configuration = $configuration
            capture_service_state = $CaptureServiceState
            observer = "independent Windows shared-mode loopback of the host mix; no control of WSL, PulseAudio or msrdc buffers"
        }
        Write-JsonAtomic -Path $hostReadyPath -Data $hostReady
        $readyWriteTimeUtc = (Get-Item -LiteralPath $hostReadyPath).LastWriteTimeUtc

        $telemetryPath = Join-Path $WorkDir "${Variant}_telemetry.jsonl"
        $playStartPath = Join-Path $WorkDir "playback_start_$Variant.json"
        $playDonePath = Join-Path $WorkDir "playback_done_$Variant.json"
        $waitDeadline = [DateTime]::UtcNow.AddSeconds($PlaybackTimeoutSec)
        $nextTelemetry = [DateTime]::UtcNow
        $observed = [ordered]@{}
        foreach ($stage in @("start", "done")) {
            $target = if ($stage -eq "start") { $playStartPath } else { $playDonePath }
            while (-not (Test-PlaybackFileFresh -Path $target -Variant $Variant -RunId $requestRunId -RequestWriteTimeUtc $requestWriteTimeUtc -ReadyWriteTimeUtc $readyWriteTimeUtc -Stage $stage)) {
                $session.PumpCapture()
                if ([DateTime]::UtcNow -ge $waitDeadline) {
                    throw "Timed out waiting for fresh $target; stale playback files were ignored"
                }
                if ([DateTime]::UtcNow -ge $nextTelemetry) {
                    $snapshot = $session.Snapshot() | ConvertTo-Json -Depth 8 -Compress
                    [System.IO.File]::AppendAllText($telemetryPath, $snapshot + [Environment]::NewLine, (New-Object System.Text.UTF8Encoding($false)))
                    $nextTelemetry = [DateTime]::UtcNow.AddSeconds(5)
                }
                Start-Sleep -Milliseconds 20
            }
            $observed["playback_${stage}_observed"] = [SkullWasapi.Host]::Stamp()
        }
        $drainDeadline = [DateTime]::UtcNow.AddSeconds($DrainSec)
        while ([DateTime]::UtcNow -lt $drainDeadline) {
            $session.PumpCapture()
            Start-Sleep -Milliseconds 10
        }
        $captureStop = $session.StopCapture()
        $run = [ordered]@{
            status = "capture_complete"
            variant = $Variant
            source_wav = $ready.SourcePath
            source_sha256 = $ready.SourceHash
            source_wav_sha256 = $ready.SourceFileHash
            source_ready_json = $ready.SourceReadyPath
            services_ready_json = $ready.ServicesReadyPath
            request_json = $requestPath
            playback_start_json = $playStartPath
            playback_done_json = $playDonePath
            host_ready_json = (Join-Path $WorkDir "host_ready_$Variant.json")
            capture_start = $captureStart
            capture_stop = $captureStop
            observed = $observed
            configuration = $configuration
            telemetry_jsonl = $telemetryPath
            bounded_post_playback_drain_s = $DrainSec
            capture_service_state = $CaptureServiceState
            observer = "Windows mix only; WSL and msrdc buffering are not controlled by this capture"
            invocation = [Environment]::CommandLine
        }
        $runPath = Join-Path $WorkDir "${Variant}_run.json"
        Write-JsonAtomic -Path $runPath -Data $run
        Invoke-Analysis -RunPath $runPath -OutputPath (Join-Path $WorkDir "capture_ok_$Variant.json")
        Get-Content -LiteralPath (Join-Path $WorkDir "capture_ok_$Variant.json") -Raw
        exit 0
    }
}
catch {
    Write-Failure -Directory $WorkDir -Name $Variant -ErrorRecord $_
    Write-Error $_
    exit 1
}
finally {
    if ($null -ne $session) {
        $session.Dispose()
    }
    if ($null -ne $captureLock) {
        $captureLock.Dispose()
    }
}
