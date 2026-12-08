using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.IO;
using System.Reflection;
using System.Text;
using System.Text.RegularExpressions;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UIEditor;
using UnityEditor;
using UnityEngine;
using Debug = UnityEngine.Debug;

namespace UET.Headless
{
    public static class UETHeadlessEntry
    {
        private sealed class Result
        {
            public string job_id;
            public bool success;
            public long duration_ms;
            public readonly List<string> artifacts = new List<string>();
            public readonly List<string> warnings = new List<string>();
            public string error;
        }

        public static void Run()
        {
            if (!Application.isBatchMode)
                throw new InvalidOperationException("UET 无头入口仅允许在 -batchmode 启动。");

            var clock = Stopwatch.StartNew();
            var result = new Result();
            string output = null;
            string loggedError = null;
            Application.LogCallback capture = (message, stack, type) =>
            {
                if (type == LogType.Warning)
                    result.warnings.Add(message);
                if ((type == LogType.Error || type == LogType.Exception || type == LogType.Assert) && loggedError == null)
                    loggedError = message;
            };
            try
            {
                output = GetArgument("-uetResult");
                var job = JObject.Parse(File.ReadAllText(GetArgument("-uetJob"), Encoding.UTF8));
                result.job_id = (string)job["job_id"];
                if (string.IsNullOrWhiteSpace(result.job_id))
                    throw new ArgumentException("缺少 job_id。");
                string action = (string)job["action"];
                var parameters = (JObject)job["params"] ?? new JObject();
                Debug.Log("[UET] " + result.job_id + " " + action);
                Application.logMessageReceived += capture;
                switch (action)
                {
                    case "REBUILD_ATLAS_AND_BUNDLE":
                        Rebuild(parameters, ReadStrings(parameters, "atlas_sprite_dirs"), false);
                        break;
                    case "REBUILD_ATLAS_BY_PATHS":
                        var paths = ReadStrings(parameters, parameters["changed_paths"] == null ? "paths" : "changed_paths");
                        Rebuild(parameters, InferSpriteDirectories(paths), true);
                        break;
                    case "TRANSLATE_EXPORT":
                        TranslateTool.ExportGameStrings();
                        string excel = Path.GetFullPath(Path.Combine(PathUtil.TranslateScriptFolder, "game.xlsx"));
                        if (!File.Exists(excel))
                            throw new FileNotFoundException("翻译导出未生成 game.xlsx。", excel);
                        result.artifacts.Add(excel);
                        break;
                    case "TRANSLATE_APPLY":
                        ApplyTranslations(ReadStrings(parameters, "types"));
                        break;
                    default:
                        throw new ArgumentException("不支持的 action：" + action);
                }
                if (loggedError != null)
                    throw new InvalidOperationException(loggedError);
                result.success = true;
            }
            catch (Exception exception)
            {
                if (exception is TargetInvocationException && exception.InnerException != null)
                    exception = exception.InnerException;
                result.error = exception.ToString();
                Debug.LogError(result.error);
            }
            finally
            {
                Application.logMessageReceived -= capture;
                result.duration_ms = clock.ElapsedMilliseconds;
                try
                {
                    if (output != null)
                        File.WriteAllText(output, JsonConvert.SerializeObject(result), new UTF8Encoding(false));
                }
                catch (Exception exception)
                {
                    result.success = false;
                    Debug.LogError("[UET] 无法写入结果：" + exception);
                }
                EditorApplication.Exit(result.success ? 0 : 1);
            }
        }

        private static string GetArgument(string name)
        {
            string[] args = Environment.GetCommandLineArgs();
            int index = Array.IndexOf(args, name);
            if (index < 0 || index + 1 >= args.Length || args[index + 1].StartsWith("-"))
                throw new ArgumentException("缺少命令行参数：" + name);
            return args[index + 1];
        }

        private static string[] ReadStrings(JObject parameters, string name)
        {
            return parameters[name]?.ToObject<string[]>() ?? Array.Empty<string>();
        }

        private static string AssetPath(string path)
        {
            if (string.IsNullOrWhiteSpace(path))
                throw new ArgumentException("资源路径不能为空。");
            string assets = Application.dataPath.Replace('\\', '/');
            string full = Path.GetFullPath(Path.IsPathRooted(path) ? path :
                Path.Combine(Path.GetDirectoryName(Application.dataPath), path)).Replace('\\', '/');
            if (!full.StartsWith(assets + "/", StringComparison.OrdinalIgnoreCase))
                throw new ArgumentException("资源路径不在项目 Assets 下：" + path);
            return "Assets" + full.Substring(assets.Length);
        }

        private static IEnumerable<string> InferSpriteDirectories(string[] paths)
        {
            foreach (string path in paths)
            {
                string asset = AssetPath(path);
                if (!File.Exists(asset))
                    continue;
                if (asset.Contains("/UIAtlas/"))
                {
                    string directory = asset.Replace("/UIAtlas/", "/UISprite/").Split('.')[0];
                    if (!Directory.Exists(directory))
                        directory = Regex.Replace(directory, "_f[0-9]+", string.Empty);
                    if (Directory.Exists(directory))
                        yield return directory;
                }
                else if (asset.Contains("/UISprite/"))
                {
                    string directory = Path.GetDirectoryName(asset);
                    if (Path.GetFileName(directory) != "UISprite")
                        yield return directory;
                }
            }
        }

        private static void Rebuild(JObject parameters, IEnumerable<string> directories, bool bundleAtlasByDefault)
        {
            AssetDatabase.Refresh(ImportAssetOptions.ForceSynchronousImport);
            var built = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (string directory in directories)
            {
                string asset = AssetPath(directory);
                if (!Directory.Exists(asset))
                    throw new DirectoryNotFoundException(asset);
                if (built.Add(asset) && !UGUIAtlasImporter.BuildTexturePackerByDirectoryPath(asset.Replace('/', Path.DirectorySeparatorChar)))
                    throw new InvalidOperationException("图集重构失败：" + asset);
            }
            if ((bool?)parameters["bundle_ui_atlas"] ?? (bundleAtlasByDefault && built.Count != 0))
            {
                AssetBundlerUIAtlas.fileFilterStr = string.Empty;
                BundleWithoutSvn(new AssetBundlerUIAtlas(), "UIAtlas");
            }
            if ((bool?)parameters["bundle_ui_texture"] ?? false)
                BundleWithoutSvn(new AssetBundlerUITexture(), "UITexture");
        }

        private static void BundleWithoutSvn(AssetBundler bundler, string type)
        {
            // 直接复用资源构建阶段。UITexture 的队列回调即使关闭自动提交也会提交版本文件。
            if (!bundler.BundleAll(out _))
                throw new InvalidOperationException("UI 资源打包失败：" + type);
        }

        private static void ApplyTranslations(string[] types)
        {
            if (Environment.CommandLine.Contains("--translateAutoSvnCommit"))
                throw new InvalidOperationException("无头流程禁止自动提交翻译。");

            // 此分支没有启用 TranslateAll，公开的 Translate(type) 会提前退出编辑器。
            // 调用同一实现的三参数重载，保留既有翻译行为并把退出交还给 Run。
            var tool = typeof(TranslateTool);
            const BindingFlags flags = BindingFlags.Static | BindingFlags.NonPublic;
            var dictionaryType = typeof(Dictionary<string, Dictionary<string, string>>);
            var load = tool.GetMethod("GetFileTranslateDictionary", flags, null, Type.EmptyTypes, null);
            var apply = tool.GetMethod("Translate", flags, null,
                new[] { typeof(string), dictionaryType.MakeByRefType(), typeof(bool) }, null);
            if (load == null || apply == null)
                throw new MissingMethodException("当前分支的 TranslateTool 签名与无头适配器不兼容。");
            var supported = new[] { "Lua", "Server", "ManagerTool", "Center", "Prefabs" };
            var dictionary = load.Invoke(null, null);
            var seen = new HashSet<string>(StringComparer.Ordinal);
            foreach (string requested in types.Length == 0 ? supported : types)
            {
                string type = requested == "LayoutPrefabs" ? "Prefabs" : requested;
                if (Array.IndexOf(supported, type) < 0)
                    throw new ArgumentException("不支持的翻译类型：" + requested);
                if (seen.Add(type))
                {
                    var args = new object[] { type, dictionary, false };
                    apply.Invoke(null, args);
                    dictionary = args[1];
                }
            }
        }
    }
}
