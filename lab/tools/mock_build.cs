// Builds climb/mockestate.py's packages as real SSIS projects with the SSIS object model, from spec.json:
// one .ispac per project, ready for catalog.deploy_project. Run by mock-estate.ps1 on the lab host (C# 5: the
// compiler behind PowerShell 5.1's Add-Type). The spec's task and component shapes are documented in
// mockestate.packages().
using System;
using System.Collections;
using System.Collections.Generic;
using System.Data.SqlClient;
using System.IO;
using System.Text;
using System.Text.RegularExpressions;
using System.Web.Script.Serialization;
using Microsoft.SqlServer.Dts.Runtime;
using Microsoft.SqlServer.Dts.Pipeline.Wrapper;
using Microsoft.SqlServer.Dts.Tasks.ExecuteSQLTask;
using RT = Microsoft.SqlServer.Dts.Runtime.Wrapper;

public static class MockBuild {
    public static string Server = "localhost,14331";
    public static string Files = @"C:\lab\mock\files";
    public static string Python = @"C:\Python312\python.exe";
    static StringBuilder Log = new StringBuilder();
    static string Step = "";

    class Col {
        public string Name, Type;
        public int Len, Prec, Scale;
    }

    // ------------------------------------------------------------------------------------ helpers --

    static IList L(object o) { return (IList)o; }
    static string S(object o) { return (string)o; }

    static string Ole(string db) {
        return "Data Source=" + Server + ";Initial Catalog=" + db + ";Provider=MSOLEDBSQL;Integrated Security=SSPI;";
    }

    static ConnectionManager Cm(Package p, string db) {
        foreach (ConnectionManager c in p.Connections) if (c.Name == db) return c;
        var cm = p.Connections.Add("OLEDB");
        cm.Name = db;
        cm.ConnectionString = Ole(db);
        return cm;
    }

    static List<Col> Describe(string db, string query) {
        var cols = new List<Col>();
        using (var c = new SqlConnection("Data Source=" + Server + ";Initial Catalog=" + db + ";Integrated Security=SSPI;")) {
            c.Open();
            var cmd = c.CreateCommand();
            cmd.CommandText = "SELECT name, system_type_name, max_length, precision, scale " +
                              "FROM sys.dm_exec_describe_first_result_set(@q, NULL, 0) ORDER BY column_ordinal";
            cmd.Parameters.AddWithValue("@q", query);
            using (var r = cmd.ExecuteReader()) {
                while (r.Read()) {
                    var t = r.GetString(1);
                    var paren = t.IndexOf('(');
                    cols.Add(new Col { Name = r.GetString(0), Type = (paren < 0 ? t : t.Substring(0, paren)).ToLowerInvariant(),
                                       Len = Convert.ToInt32(r.GetValue(2)), Prec = Convert.ToInt32(r.GetValue(3)),
                                       Scale = Convert.ToInt32(r.GetValue(4)) });
                }
            }
        }
        return cols;
    }

    static Col Find(List<Col> cols, string name) {
        foreach (var c in cols) if (string.Equals(c.Name, name, StringComparison.OrdinalIgnoreCase)) return c;
        return null;
    }

    // SSIS type for a SQL Server column: (type, length, precision, scale, code page)
    static object[] Dt(Col c) {
        switch (c.Type) {
            case "int": return new object[] { RT.DataType.DT_I4, 0, 0, 0, 0 };
            case "smallint": return new object[] { RT.DataType.DT_I2, 0, 0, 0, 0 };
            case "tinyint": return new object[] { RT.DataType.DT_UI1, 0, 0, 0, 0 };
            case "bigint": return new object[] { RT.DataType.DT_I8, 0, 0, 0, 0 };
            case "bit": return new object[] { RT.DataType.DT_BOOL, 0, 0, 0, 0 };
            case "char": case "varchar": return new object[] { RT.DataType.DT_STR, c.Len, 0, 0, 1252 };
            case "nchar": case "nvarchar": return new object[] { RT.DataType.DT_WSTR, c.Len / 2, 0, 0, 0 };
            case "decimal": case "numeric": return new object[] { RT.DataType.DT_NUMERIC, 0, c.Prec, c.Scale, 0 };
            case "money": return new object[] { RT.DataType.DT_CY, 0, 0, 0, 0 };
            case "date": return new object[] { RT.DataType.DT_DBDATE, 0, 0, 0, 0 };
            case "datetime": return new object[] { RT.DataType.DT_DBTIMESTAMP, 0, 0, 0, 0 };
            case "datetime2": return new object[] { RT.DataType.DT_DBTIMESTAMP2, 0, 0, c.Scale, 0 };
            case "uniqueidentifier": return new object[] { RT.DataType.DT_GUID, 0, 0, 0, 0 };
        }
        throw new Exception("no SSIS type for " + c.Type + " (" + c.Name + ")");
    }

    // "numeric(19,4)", "dbDate", "int": the spec's conversion types
    static object[] DtOf(string spec) {
        var m = Regex.Match(spec, @"^(\w+)(?:\((\d+)(?:,(\d+))?\))?$");
        var name = m.Groups[1].Value.ToLowerInvariant();
        if (name == "dbdate") return new object[] { RT.DataType.DT_DBDATE, 0, 0, 0, 0 };
        var c = new Col { Name = spec, Type = name };
        if (m.Groups[2].Success) { c.Prec = int.Parse(m.Groups[2].Value); c.Len = c.Prec; }
        if (m.Groups[3].Success) c.Scale = int.Parse(m.Groups[3].Value);
        if (name == "nvarchar" || name == "nchar") c.Len *= 2;
        return Dt(c);
    }

    static void SetType(CManagedComponentWrapper w, int output, int col, object[] t) {
        Step = "SetOutputColumnDataTypeProperties " + Where; w.SetOutputColumnDataTypeProperties(output, col, (RT.DataType)t[0], (int)t[1], (int)t[2], (int)t[3], (int)t[4]);
    }

    // ------------------------------------------------------------------------------------ control flow --

    static Executable Previous;

    static void Chain(IDTSSequence seq, Executable e) {
        if (Previous != null) seq.PrecedenceConstraints.Add(Previous, e);
        Previous = e;
    }

    static TaskHost Sql(Package p, IDTSSequence seq, string db, string name, string sql) {
        var th = (TaskHost)seq.Executables.Add("STOCK:SQLTask");
        th.Name = name;
        th.Properties["Connection"].SetValue(th, Cm(p, db).ID);
        th.Properties["SqlStatementSource"].SetValue(th, sql);
        return th;
    }

    static void OnError(Package p, string audit) {
        var eh = (DtsEventHandler)p.EventHandlers.Add("OnError");
        var th = (TaskHost)eh.Executables.Add("STOCK:SQLTask");
        th.Name = "SQL 1";
        th.Properties["Connection"].SetValue(th, Cm(p, audit).ID);
        th.Properties["SqlStatementSource"].SetValue(th, "INSERT INTO dbo.ErrorLog (Package, Message) VALUES (?, ?)");
        var t = (ExecuteSQLTask)th.InnerObject;
        string[] vars = { "System::PackageName", "System::ErrorDescription" };
        for (int i = 0; i < vars.Length; i++) {
            var b = (IDTSParameterBinding)t.ParameterBindings.Add();
            b.ParameterName = i.ToString();
            b.DtsVariableName = vars[i];
            b.ParameterDirection = ParameterDirections.Input;
            b.DataType = 130;        // NVARCHAR on an OLE DB connection
            b.ParameterSize = -1;
        }
    }

    static Package BuildPackage(string name, IDictionary spec, string audit) {
        var p = new Package { Name = name, ProtectionLevel = DTSProtectionLevel.DontSaveSensitive };
        Previous = null;
        int i = 0;
        foreach (var o in L(spec["tasks"])) {
            i++;
            var t = L(o);
            var kind = S(t[0]);
            Executable e;
            if (kind == "sql") {
                e = Sql(p, p, S(t[1]), "SQL " + i, S(t[2]));
            } else if (kind == "expr") {
                p.Parameters.Add("SourceTable", TypeCode.String).Value = "dbo.SalesExport";
                p.Variables.Add("FromMonth", false, "User", "2020-01");
                var th = Sql(p, p, S(t[1]), "SQL " + i, "SELECT 1");
                th.SetExpression("SqlStatementSource", S(t[2]));
                e = th;
            } else if (kind == "flow") {
                var th = (TaskHost)p.Executables.Add("STOCK:PipelineTask");
                th.Name = "Flow " + i;
                BuildFlow(p, (MainPipe)th.InnerObject, L(t[1]));
                e = th;
            } else if (kind == "exec") {
                var th = (TaskHost)p.Executables.Add("STOCK:ExecutePackageTask");
                th.Name = "Run " + S(t[1]);
                th.Properties["UseProjectReference"].SetValue(th, true);
                th.Properties["PackageName"].SetValue(th, S(t[1]) + ".dtsx");
                e = th;
            } else if (kind == "process") {
                var th = (TaskHost)p.Executables.Add("STOCK:ExecuteProcessTask");
                th.Name = "Run " + i;
                th.Properties["Executable"].SetValue(th, Python);
                th.Properties["Arguments"].SetValue(th, S(t[1]));
                th.Properties["WorkingDirectory"].SetValue(th, Files);
                e = th;
            } else if (kind == "script") {
                // A Script task needs code compiled with VSTA, which a build from code cannot give it: it is kept,
                // disabled, so the package's shape stays and it still runs.
                var th = (TaskHost)p.Executables.Add("STOCK:ScriptTask");
                th.Name = "Script " + i;
                th.Description = S(t[1]);
                th.Disable = true;
                e = th;
            } else {
                throw new Exception("unknown task " + kind);
            }
            Chain(p, e);
        }
        if (spec.Contains("on_error") && (bool)spec["on_error"]) OnError(p, audit);
        return p;
    }

    // --------------------------------------------------------------------------------------- data flow --

    class Flow {
        public Package Pkg;
        public MainPipe Pipe;
        public IDTSOutput100 Current;
        public List<string> Order = new List<string>();
        public List<Col> Target = new List<Col>();    // the final destination's columns, for new columns' types
    }

    static string Where = "";

    static IDTSComponentMetaData100 New(Flow f, string cls, string name, out CManagedComponentWrapper w) {
        Where = name;
        var c = f.Pipe.ComponentMetaDataCollection.New();
        c.ComponentClassID = cls;
        w = c.Instantiate();
        w.ProvideComponentProperties();
        c.Name = name;
        f.Order.Add(name);
        return c;
    }

    static void Connect(IDTSComponentMetaData100 c, ConnectionManager cm) {
        c.RuntimeConnectionCollection[0].ConnectionManager = DtsConvert.GetExtendedInterface(cm);
        c.RuntimeConnectionCollection[0].ConnectionManagerID = cm.ID;
    }

    static void Refresh(CManagedComponentWrapper w) {
        Step = "ReinitializeMetaData " + Where;
        w.AcquireConnections(null);
        w.ReinitializeMetaData();
        w.ReleaseConnections();
    }

    static void Attach(Flow f, IDTSOutput100 from, IDTSComponentMetaData100 to) {
        f.Pipe.PathCollection.New().AttachPathAndPropagateNotifications(from, to.InputCollection[0]);
    }

    static IDTSOutput100 MainOutput(IDTSComponentMetaData100 c) {
        foreach (IDTSOutput100 o in c.OutputCollection) if (!o.IsErrorOut) return o;
        throw new Exception(c.Name + " has no output");
    }

    // The input column a name means: the one from the component nearest upstream (a converted Price over the source's).
    static IDTSVirtualInputColumn100 Virtual(Flow f, IDTSVirtualInput100 vin, string name) {
        IDTSVirtualInputColumn100 best = null;
        int rank = -1;
        foreach (IDTSVirtualInputColumn100 v in vin.VirtualInputColumnCollection) {
            if (!string.Equals(v.Name, name, StringComparison.OrdinalIgnoreCase)) continue;
            var r = f.Order.IndexOf(v.UpstreamComponentName);
            if (r > rank) { best = v; rank = r; }
        }
        return best;
    }

    // An expression with column names, as SSIS keeps it: each column as #lineage ID. Also marks them read-only.
    static string Lineage(Flow f, CManagedComponentWrapper w, IDTSInput100 input, IDTSVirtualInput100 vin, string expr,
                          string replaced) {
        var parts = Regex.Split(expr, "(\"(?:[^\"\\\\]|\\\\.)*\")");
        var sb = new StringBuilder();
        foreach (var part in parts) {
            if (part.StartsWith("\"")) { sb.Append(part); continue; }
            sb.Append(Regex.Replace(part, @"(?<![@:\w\[])\b([A-Za-z_]\w*)\b(?!\s*\()", m => {
                var name = m.Groups[1].Value;
                if (name.StartsWith("DT_")) return name;
                var v = Virtual(f, vin, name);
                if (v == null) return name;
                if (!string.Equals(name, replaced, StringComparison.OrdinalIgnoreCase))
                    Step = "SetUsageType " + Where; w.SetUsageType(input.ID, vin, v.LineageID, DTSUsageType.UT_READONLY);
                return "#" + v.LineageID;
            }));
        }
        return sb.ToString();
    }

    static IDTSComponentMetaData100 OleDbDestination(Flow f, string name, string db, string table, IDTSOutput100 from) {
        CManagedComponentWrapper w;
        var c = New(f, "Microsoft.OLEDBDestination", name, out w);
        Connect(c, Cm(f.Pkg, db));
        Step = "SetComponentProperty " + Where; w.SetComponentProperty("AccessMode", 3);
        Step = "SetComponentProperty " + Where; w.SetComponentProperty("OpenRowset", Bracket(table));
        Step = "SetComponentProperty " + Where; w.SetComponentProperty("FastLoadOptions", "TABLOCK,CHECK_CONSTRAINTS");
        Attach(f, from, c);
        Refresh(w);
        var input = c.InputCollection[0];
        var vin = input.GetVirtualInput();
        foreach (IDTSExternalMetadataColumn100 x in input.ExternalMetadataColumnCollection) {
            var v = Virtual(f, vin, x.Name);
            if (v == null) { Log.AppendLine("  " + name + ": no input for " + table + "." + x.Name); continue; }
            Step = "SetUsageType " + Where; var ic = w.SetUsageType(input.ID, vin, v.LineageID, DTSUsageType.UT_READONLY);
            Step = "MapInputColumn " + Where; w.MapInputColumn(input.ID, ic.ID, x.ID);
        }
        return c;
    }

    static string Bracket(string table) {
        var p = table.Split('.');
        return "[" + p[0] + "].[" + p[1] + "]";
    }

    static ConnectionManager FlatFile(Package p, string file, bool header) {
        var cm = p.Connections.Add("FLATFILE");
        cm.Name = file;
        cm.ConnectionString = Path.Combine(Files, file + ".csv");
        cm.Properties["Format"].SetValue(cm, "Delimited");
        cm.Properties["ColumnNamesInFirstDataRow"].SetValue(cm, header);
        cm.Properties["CodePage"].SetValue(cm, 1252);
        cm.Properties["HeaderRowDelimiter"].SetValue(cm, "\r\n");
        return cm;
    }

    static void FlatColumn(RT.IDTSConnectionManagerFlatFile100 ff, string name, bool last, object[] t) {
        var fc = ff.Columns.Add();
        fc.ColumnType = "Delimited";
        fc.ColumnDelimiter = last ? "\r\n" : ";";
        fc.DataType = (RT.DataType)t[0];
        fc.MaximumWidth = (int)t[1];
        fc.DataPrecision = (int)t[2];
        fc.DataScale = (int)t[3];
        ((RT.IDTSName100)fc).Name = name;
    }

    static void BuildFlow(Package p, MainPipe pipe, IList comps) {
        var f = new Flow { Pkg = p, Pipe = pipe };
        foreach (var o in comps) {
            var c = L(o);
            if (S(c[0]) == "dst") f.Target = Describe(S(c[1]), "SELECT * FROM " + S(c[2]));
        }
        int i = 0;
        foreach (var o in comps) {
            i++;
            var c = L(o);
            var kind = S(c[0]);
            var name = char.ToUpper(kind[0]) + kind.Substring(1) + " " + i;
            CManagedComponentWrapper w;
            IDTSComponentMetaData100 m;
            if (kind == "src") {
                m = New(f, "Microsoft.OLEDBSource", name, out w);
                Connect(m, Cm(p, S(c[1])));
                var what = S(c[2]);
                if (what.TrimStart().StartsWith("SELECT", StringComparison.OrdinalIgnoreCase)) {
                    Step = "SetComponentProperty " + Where; w.SetComponentProperty("AccessMode", 2);
                    Step = "SetComponentProperty " + Where; w.SetComponentProperty("SqlCommand", what);
                } else {
                    Step = "SetComponentProperty " + Where; w.SetComponentProperty("AccessMode", 0);
                    Step = "SetComponentProperty " + Where; w.SetComponentProperty("OpenRowset", Bracket(what));
                }
                Refresh(w);
                f.Current = MainOutput(m);
            } else if (kind == "filesrc") {
                var cm = FlatFile(p, S(c[1]), true);
                var ff = (RT.IDTSConnectionManagerFlatFile100)cm.InnerObject;
                var cols = L(c[2]);
                for (int k = 0; k < cols.Count; k++)
                    FlatColumn(ff, S(cols[k]), k == cols.Count - 1, new object[] { RT.DataType.DT_STR, 50, 0, 0, 1252 });
                m = New(f, "Microsoft.FlatFileSource", name, out w);
                Connect(m, cm);
                Refresh(w);
                f.Current = MainOutput(m);
            } else if (kind == "dst") {
                OleDbDestination(f, name, S(c[1]), S(c[2]), f.Current);
            } else if (kind == "filedst") {
                var cm = FlatFile(p, S(c[1]), true);
                var ff = (RT.IDTSConnectionManagerFlatFile100)cm.InnerObject;
                var cols = f.Current.OutputColumnCollection;
                var upstream = new List<IDTSOutputColumn100>();
                foreach (IDTSOutputColumn100 oc in cols) upstream.Add(oc);
                for (int k = 0; k < upstream.Count; k++) {
                    var oc = upstream[k];
                    FlatColumn(ff, oc.Name, k == upstream.Count - 1,
                               new object[] { oc.DataType, oc.Length, oc.Precision, oc.Scale, oc.CodePage });
                }
                m = New(f, "Microsoft.FlatFileDestination", name, out w);
                Connect(m, cm);
                Step = "SetComponentProperty " + Where; w.SetComponentProperty("Overwrite", true);
                Attach(f, f.Current, m);
                Refresh(w);
                var input = m.InputCollection[0];
                var vin = input.GetVirtualInput();
                foreach (IDTSExternalMetadataColumn100 x in input.ExternalMetadataColumnCollection) {
                    var v = Virtual(f, vin, x.Name);
                    Step = "SetUsageType " + Where; var ic = w.SetUsageType(input.ID, vin, v.LineageID, DTSUsageType.UT_READONLY);
                    Step = "MapInputColumn " + Where; w.MapInputColumn(input.ID, ic.ID, x.ID);
                }
            } else if (kind == "derived") {
                m = New(f, "Microsoft.DerivedColumn", name, out w);
                Attach(f, f.Current, m);
                var input = m.InputCollection[0];
                var vin = input.GetVirtualInput();
                var output = MainOutput(m);
                foreach (var d in L(c[1])) {
                    var col = S(L(d)[0]);
                    var expr = S(L(d)[1]);
                    var existing = Virtual(f, vin, col);
                    var lineage = Lineage(f, w, input, vin, expr, existing != null ? col : null);
                    if (existing != null) {
                        Step = "SetUsageType " + Where; var ic = w.SetUsageType(input.ID, vin, existing.LineageID, DTSUsageType.UT_READWRITE);
                        Step = "SetInputColumnProperty " + Where; w.SetInputColumnProperty(input.ID, ic.ID, "Expression", lineage);
                        Step = "SetInputColumnProperty " + Where; w.SetInputColumnProperty(input.ID, ic.ID, "FriendlyExpression", expr);
                    } else {
                        Step = "InsertOutputColumnAt " + Where; var oc = w.InsertOutputColumnAt(output.ID, output.OutputColumnCollection.Count, col, "");
                        var target = Find(f.Target, col);
                        if (target == null) throw new Exception(name + ": no target column to type " + col);
                        SetType(w, output.ID, oc.ID, Dt(target));
                        Step = "SetOutputColumnProperty " + Where; w.SetOutputColumnProperty(output.ID, oc.ID, "Expression", lineage);
                        Step = "SetOutputColumnProperty " + Where; w.SetOutputColumnProperty(output.ID, oc.ID, "FriendlyExpression", expr);
                    }
                }
                f.Current = output;
            } else if (kind == "convert") {
                m = New(f, "Microsoft.DataConvert", name, out w);
                Attach(f, f.Current, m);
                var input = m.InputCollection[0];
                var vin = input.GetVirtualInput();
                var output = MainOutput(m);
                foreach (var d in L(c[1])) {
                    var col = S(L(d)[0]);
                    var v = Virtual(f, vin, col);
                    Step = "SetUsageType " + Where; w.SetUsageType(input.ID, vin, v.LineageID, DTSUsageType.UT_READONLY);
                    Step = "InsertOutputColumnAt " + Where; var oc = w.InsertOutputColumnAt(output.ID, output.OutputColumnCollection.Count, col, "");
                    SetType(w, output.ID, oc.ID, DtOf(S(L(d)[1])));
                    Step = "SetOutputColumnProperty " + Where; w.SetOutputColumnProperty(output.ID, oc.ID, "SourceInputColumnLineageID", v.LineageID);
                }
                f.Current = output;
            } else if (kind == "lookup") {
                var db = S(c[1]);
                var query = S(c[2]);
                m = New(f, "Microsoft.Lookup", name, out w);
                Connect(m, Cm(p, db));
                Step = "SetComponentProperty " + Where; w.SetComponentProperty("SqlCommand", query);
                Step = "SetComponentProperty " + Where; w.SetComponentProperty("NoMatchBehavior", S(c[5]) == "redirect" ? 1 : 0);
                Attach(f, f.Current, m);
                Refresh(w);
                var input = m.InputCollection[0];
                var vin = input.GetVirtualInput();
                foreach (var j in L(c[3])) {
                    var v = Virtual(f, vin, S(L(j)[0]));
                    Step = "SetUsageType " + Where; var ic = w.SetUsageType(input.ID, vin, v.LineageID, DTSUsageType.UT_READONLY);
                    Step = "SetInputColumnProperty " + Where; w.SetInputColumnProperty(input.ID, ic.ID, "JoinToReferenceColumn", S(L(j)[1]));
                }
                IDTSOutput100 match = null;
                foreach (IDTSOutput100 o2 in m.OutputCollection) if (o2.Name == "Lookup Match Output") match = o2;
                foreach (var r in L(c[4])) {
                    Step = "InsertOutputColumnAt " + Where; var oc = w.InsertOutputColumnAt(match.ID, match.OutputColumnCollection.Count, S(r), "");
                    Step = "SetOutputColumnProperty " + Where; w.SetOutputColumnProperty(match.ID, oc.ID, "CopyFromReferenceColumn", S(r));
                }
                if (S(c[5]) == "ignore") match.ErrorRowDisposition = DTSRowDisposition.RD_IgnoreFailure;
                f.Current = match;
            } else if (kind == "split") {
                m = New(f, "Microsoft.ConditionalSplit", name, out w);
                Attach(f, f.Current, m);
                var input = m.InputCollection[0];
                var vin = input.GetVirtualInput();
                IDTSOutput100 fallback = null;
                foreach (IDTSOutput100 o2 in m.OutputCollection)
                    if (!o2.IsErrorOut && (bool)o2.CustomPropertyCollection["IsDefaultOut"].Value) fallback = o2;
                var order = 0;
                var outputs = new List<IDTSOutput100>();
                foreach (var cond in L(c[1])) {
                    Step = "InsertOutput " + Where; var o2 = w.InsertOutput(DTSInsertPlacement.IP_BEFORE, fallback.ID);
                    o2.Name = S(L(cond)[0]);
                    var expr = S(L(cond)[1]);
                    Step = "SetOutputProperty " + Where; w.SetOutputProperty(o2.ID, "Expression", Lineage(f, w, input, vin, expr, null));
                    Step = "SetOutputProperty " + Where; w.SetOutputProperty(o2.ID, "FriendlyExpression", expr);
                    Step = "SetOutputProperty " + Where; w.SetOutputProperty(o2.ID, "EvaluationOrder", order++);
                    outputs.Add(o2);
                }
                if (c[2] != null) {
                    var reject = L(c[2]);
                    OleDbDestination(f, "Dst " + (100 + i), S(reject[0]), S(reject[1]), outputs[0]);
                }
                f.Current = fallback;
            } else if (kind == "agg") {
                m = New(f, "Microsoft.Aggregate", name, out w);
                Attach(f, f.Current, m);
                var input = m.InputCollection[0];
                var vin = input.GetVirtualInput();
                var output = MainOutput(m);
                foreach (var g in L(c[1])) AggColumn(f, w, input, vin, output, S(g), S(g), 0);
                var codes = new Dictionary<string, int> { { "count", 3 }, { "sum", 4 }, { "avg", 5 }, { "min", 6 }, { "max", 7 } };
                foreach (var a in L(c[2])) AggColumn(f, w, input, vin, output, S(L(a)[1]), S(L(a)[2]), codes[S(L(a)[0])]);
                f.Current = output;
            } else {
                throw new Exception("unknown component " + kind);
            }
        }
    }

    static void AggColumn(Flow f, CManagedComponentWrapper w, IDTSInput100 input, IDTSVirtualInput100 vin,
                          IDTSOutput100 output, string source, string alias, int type) {
        var v = Virtual(f, vin, source);
        Step = "SetUsageType " + Where; var ic = w.SetUsageType(input.ID, vin, v.LineageID, DTSUsageType.UT_READONLY);
        Step = "InsertOutputColumnAt " + Where; var oc = w.InsertOutputColumnAt(output.ID, output.OutputColumnCollection.Count, alias, "");
        Step = "SetOutputColumnProperty " + Where; w.SetOutputColumnProperty(output.ID, oc.ID, "AggregationType", type);
        Step = "SetOutputColumnProperty " + Where; w.SetOutputColumnProperty(output.ID, oc.ID, "AggregationColumnId", ic.LineageID);
    }

    // ------------------------------------------------------------------------------------------ projects --

    public static string Build(string specPath, string outDir) {
        var spec = (IDictionary)new JavaScriptSerializer { MaxJsonLength = int.MaxValue }
            .DeserializeObject(File.ReadAllText(specPath, Encoding.UTF8));
        var audit = S(spec["audit"]);
        Directory.CreateDirectory(outDir);
        foreach (DictionaryEntry proj in (IDictionary)spec["projects"]) {
            var project = Project.CreateProject();
            project.Name = (string)proj.Key;
            project.ProtectionLevel = DTSProtectionLevel.DontSaveSensitive;
            foreach (DictionaryEntry pkg in (IDictionary)proj.Value) {
                Package p;
                try {
                    p = BuildPackage((string)pkg.Key, (IDictionary)pkg.Value, audit);
                } catch (Exception ex) {
                    throw new Exception(proj.Key + "/" + pkg.Key + " at " + Step + ": " + ex.Message, ex);
                }
                var events = new Collect();
                p.Validate(null, null, events, null);
                foreach (var err in events.Errors) Log.AppendLine("  " + proj.Key + "/" + pkg.Key + " validation: " + err);
                project.PackageItems.Add(p, pkg.Key + ".dtsx");
            }
            project.SaveTo(Path.Combine(outDir, proj.Key + ".ispac"));
            project.Dispose();
            Log.AppendLine("built " + proj.Key + ".ispac");
        }
        return Log.ToString();
    }

    class Collect : DefaultEvents {
        public List<string> Errors = new List<string>();
        public override bool OnError(DtsObject source, int errorCode, string subComponent, string description,
                                     string helpFile, int helpContext, string idofInterfaceWithError) {
            Errors.Add(subComponent + ": " + description);
            return false;
        }
    }
}
